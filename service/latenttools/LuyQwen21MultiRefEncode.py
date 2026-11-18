import collections
import hashlib
import math

import node_helpers
import comfy.utils
import comfy.model_management
import torch
from comfy_api.latest import io


MAX_IMAGES = 5
_CACHE_LIMIT = 16


def _text_fingerprint(text):
    return hashlib.md5(str(text or "").encode("utf-8", "surrogatepass")).hexdigest()


def _image_fingerprint(image):
    """内容指纹：16x16 均值/峰值缩略图，避免对整张大图哈希。"""
    if not isinstance(image, torch.Tensor):
        return "none"
    t = image[:1].detach().float()
    if t.ndim == 3:
        t = t.unsqueeze(0)
    height, width, channels = t.shape[1], t.shape[2], t.shape[-1]
    pad = torch.nn.functional.pad(t, (0, max(0, 4 - channels)))
    mean = torch.nn.functional.adaptive_avg_pool2d(pad, (16, 16))
    peak = torch.nn.functional.adaptive_max_pool2d(pad, (16, 16))
    digest = hashlib.md5(
        mean.mul(2048).round().to(torch.int32).contiguous().numpy().tobytes()
        + peak.mul(2048).round().to(torch.int32).contiguous().numpy().tobytes()
    ).hexdigest()[:16]
    return f"{digest}:{height}x{width}x{channels}"


def _clone_conditioning(conditioning):
    """只复制 meta，张量按引用共享，避免下游原地改写（controlnet 等）污染缓存。"""
    return [[item[0], dict(item[1])] for item in conditioning]


def _resize_slot(image, resolution):
    """官方 TextEncodeQwenImage21 的参考图缩放：按面积保持比例、取 32 倍数（NHWC）。"""
    samples = image[:1].movedim(-1, 1)
    if int(resolution) > 0:
        ratio = samples.shape[3] / samples.shape[2]
        width = round(math.sqrt(resolution * resolution * ratio) / 32) * 32
        height = round(math.sqrt(resolution * resolution / ratio) / 32) * 32
    else:
        width, height = round(samples.shape[3] / 32) * 32, round(samples.shape[2] / 32) * 32
    width, height = max(32, width), max(32, height)
    if (width, height) == (samples.shape[3], samples.shape[2]):
        s = image[:1]
    else:
        s = comfy.utils.common_upscale(samples, width, height, "lanczos", "disabled").movedim(1, -1)
    return s, width, height


class LuyQwen21MultiRefEncode(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="LuyQwen21MultiRefEncode",
            display_name="Luy-Qwen2.1多图条件（latent 插槽）",
            category="luy/条件",
            description=(
                "纯文本编码，不做 LLM 生成：每张参考图 VAE 编码成 latent，作为 reference_latents "
                "按 image_slots 插入条件序列（与 TextEncodeQwenImage21 / sum_qwenImage21 同一机制）。"
                "接 VAE 时视觉塔的输出 token 会被丢弃，画面靠 latent 传给 DiT；不接 VAE 则只走视觉塔。"
                "输出 latent 尺寸取自第一张图。image1 必需，image2~image5 可选。"
            ),
            inputs=[
                io.Clip.Input("clip", display_name="CLIP"),
                io.String.Input("prompt", multiline=True, dynamic_prompts=True, display_name="提示词"),
                io.String.Input("negative_prompt", default="blur", multiline=True, dynamic_prompts=True,
                                display_name="负面提示词", tooltip="默认 blur，不建议修改"),
                io.Vae.Input("vae", optional=True, display_name="VAE",
                             tooltip="接 VAE 才会把参考图转成 reference_latents；不接则只走视觉塔（keep_vision）。"),
                io.Int.Input("resolution", default=1024, min=0, max=4096, step=32,
                             display_name="参考图分辨率",
                             tooltip="参考图缩放到 resolution x resolution 的面积（按 32 取整、保持宽高比）。"
                                     "0 = 各自原尺寸，只做 32 倍数取整。"),
                io.Image.Input("image1", display_name="图1"),
                io.Image.Input("image2", optional=True, display_name="图2"),
                io.Image.Input("image3", optional=True, display_name="图3"),
                io.Image.Input("image4", optional=True, display_name="图4"),
                io.Image.Input("image5", optional=True, display_name="图5"),
                io.Int.Input("vision_max_side", default=1024, min=0, max=2048, step=32, optional=True,
                             display_name="视觉图长边",
                             tooltip="参考图送入文本编码器视觉分支时的长边上限（32 倍数），0 = 不降。"
                                     "接 VAE 时视觉 token 本会被丢弃，降分辨率几乎无损但省 prefill 计算。"),
                io.Boolean.Input("split_batch", default=False, optional=True, display_name="batch拆槽",
                                 tooltip="打开后，每个输入里的每一帧都算一个独立槽位（多图 batch 会拆成多张）；"
                                         "关闭时每个输入只取第 1 帧。"),
                io.Boolean.Input("use_cache", default=True, optional=True, display_name="启用缓存",
                                 tooltip="按提示词 + 图片内容指纹缓存编码结果，只改采样参数时不重跑文本编码器。"),
            ],
            outputs=[
                io.Conditioning.Output(display_name="positive"),
                io.Conditioning.Output(display_name="negative"),
                io.Latent.Output(display_name="latent", tooltip="空 latent，尺寸取自图1（每张图都按 32 倍数对齐）。"),
            ],
        )

    _cache = collections.OrderedDict()

    @classmethod
    def execute(cls, clip, prompt, negative_prompt="blur", vae=None, resolution=1024,
                image1=None, image2=None, image3=None, image4=None, image5=None,
                vision_max_side=1024, split_batch=False, use_cache=True) -> io.NodeOutput:
        given = [image1, image2, image3, image4, image5][:MAX_IMAGES]
        slots = []
        for image in given:
            if image is None:
                continue
            if split_batch and isinstance(image, torch.Tensor) and image.ndim == 4 and image.shape[0] > 1:
                slots.extend(image[row:row + 1] for row in range(image.shape[0]))
            else:
                slots.append(image[:1])
        if not slots:
            raise ValueError("LuyQwen21MultiRefEncode: 至少要连接一张图片（image1）")

        key = (id(clip), id(vae), _text_fingerprint(prompt), _text_fingerprint(negative_prompt),
               int(resolution), int(vision_max_side), tuple(_image_fingerprint(slot) for slot in slots))
        if use_cache:
            cached = cls._cache.get(key)
            if cached is not None:
                cls._cache.move_to_end(key)
                positive, negative, latent = cached
                return io.NodeOutput(_clone_conditioning(positive), _clone_conditioning(negative), dict(latent))

        ref_latents = []
        images_vl = []
        latent_w = latent_h = int(resolution) or 1024

        for slot in slots:
            s, width, height = _resize_slot(slot, resolution)               # NHWC
            if not images_vl:
                latent_w, latent_h = width, height
            rgb = s[:, :, :, :3]
            if s.shape[-1] > 3:
                # 视觉塔看 alpha 合到白底（与官方一致），VAE 保留全部通道
                rgb = rgb * s[:, :, :, 3:] + (1.0 - s[:, :, :, 3:])
            cap = int(vision_max_side or 0)
            if vae is not None and cap > 0 and max(width, height) > cap:
                scale = cap / max(width, height)
                vis_w = max(32, int(width * scale) // 32 * 32)
                vis_h = max(32, int(height * scale) // 32 * 32)
                rgb = comfy.utils.common_upscale(rgb.movedim(-1, 1), vis_w, vis_h, "lanczos", "disabled").movedim(1, -1)
            images_vl.append(rgb)
            if vae is not None:
                ref_latents.append(vae.encode(s))

        # 视觉分支降采样只改变 vision span 长度；image_slots 按 kept token 计数排布，
        # 参考 latent 的插入位置不受影响（见 comfy/ldm/qwen_image21/model.py build_sequence）。
        keep_vision = len(ref_latents) == 0
        positive = clip.encode_from_tokens_scheduled(
            clip.tokenize(prompt, images=images_vl, keep_vision=keep_vision, prevent_empty_text=True)
        )
        negative = clip.encode_from_tokens_scheduled(
            clip.tokenize(negative_prompt, images=images_vl, keep_vision=keep_vision, prevent_empty_text=True)
        )
        if ref_latents:
            positive = node_helpers.conditioning_set_values(positive, {"reference_latents": ref_latents}, append=True)
            negative = node_helpers.conditioning_set_values(negative, {"reference_latents": ref_latents}, append=True)

        latent = {"samples": torch.zeros([1, 64, latent_h // 16, latent_w // 16],
                                         device=comfy.model_management.intermediate_device())}
        if use_cache:
            cls._cache[key] = (positive, negative, latent)
            cls._cache.move_to_end(key)
            while len(cls._cache) > _CACHE_LIMIT:
                cls._cache.popitem(last=False)
        return io.NodeOutput(positive, negative, latent)
