import os
import sys
import importlib.util
import traceback
import nodes as comfy_nodes

# 初始化映射字典
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

# 自定义显示名映射（保留你原来的个性化名称）
CUSTOM_DISPLAY_NAMES = {
    "Any2Number": "Luy-Any2Number",
    "Any2String": "Luy-Any2String",
    "LuyEmptyLatentImage": "Luy-空Latent",
    "LuyLoadLatent": "Luy-加载Latent",
    "LuySaveLatent": "Luy-保存Latent",
    "SingleImageLoader": "Luy-单张图片加载",
    "StringArrayIndexer": "Luy-读取数组值",
    "PromptGenerator":"Luy-画图提示词",
    "AnimaPromptNode":"Luy-动漫Tag提示词",
    "MetaTokenNode":"Luy-MetaToken提示词",
    "Wan22PromptSelector":"Luy-Wan2.2提示词",
    "ImageMaskNode": "Luy-添加蒙版",
    "SavePNGZIP_and_Preview_RGBA_AnimatedWEBP": "Luy-RGBA图层转视频",
    "MaskedImage2Png": "Luy-遮罩转PNG",
    "MaskColorFill":"Luy-遮罩转填充",
    "DrawImageBbox":"Luy-绘制Bbox",
    "LuySdxlLoraLoader": "Luy-加载lora模型(SDXL)",
    "LuyLoraLoaderModelOnlyALL": "Luy-加载lora模型(FLUX|QWEN|QWEN-EDIT)",
    "LuyLoraLoaderModelOnlyFLUX": "Luy-加载lora模型(FLUX)",
    "LuyLoraLoaderModelOnlyQWEN": "Luy-加载lora模型(QWEN)",
    "LuyLoraLoaderModelOnlyQWENEDIT": "Luy-加载lora模型(QWEN-EDIT)",
    "LuyLoraLoaderModelOnlyByDir":"Luy-通过目录加载lora模型",
    "UpdateLoraMetaData":"Luy-更新元数据",
    "LoraLoaderWithTrigger":"Luy-Lora加载器（带触发词）",
    "CJPowerLoraLoader":"Luy-Lora加载器+触发词",
    "QwenEditAddLlamaTemplate":"Luy-千问编码器",
    "ImageDeal":"Luy-Qwen3-VL图片反推",
    "ChatDeal":"Luy-GPT语言大模型",
    "Qwen3Deal":"Luy-Qwen3语言大模型",
    "LuyTextGenerate":"Luy-文本生成(CLIP)",
    "MultiFunAINode":"Luy-AI多功能语言大模型",
    "StringJoinDeal":"Luy-字符串处理",
    "StringSplitDeal":"Luy-字符串拆分",
    "StringMergeDeal":"Luy-字符串拼接",
    "ForItemByIndex":"Luy-循环取行文本",
    "FileReadDeal":"Luy-读取txt文件",
    "FileSaveDeal":"Luy-写入txt到文件夹",
    "LoadImageUtils":"Luy-加载图片",
    "FolderSelectNode":"Luy-选择文件夹",
    "VRAMClean":"Luy-清除显存占用",
    "ConditionalSkip":"Luy-跳过分支",
    "LuyLoadImageBatch":"Luy-批量加载",
    "MultiFrameVideo":"Luy-多帧视频处理",
    "VisClipCopyImageReference":"Luy-视觉参考",
    "LuyWanImageToVideoSVIPro":"Luy-图像转视频SVIPlus",
    "QwenPlusMultiangleCameraNode": "Luy-镜头视角控制（魔改版）",
    "QwenLoraMultiangleCameraNode": "Luy-镜头视角控制（Lora标准版）",
    "Flux2LoraMultiangleCameraNode": "Luy-Flux2镜头视角控制（72位姿）",
    "QwenMultiangleLightningNode":"Luy-多角度光照控制节点",
    "EditPromptNode":"Luy-自定义提示词",
    "PainterFLF2V":"Luy-Painter首尾帧",
    "PainterLongVideo":"Luy-Painter长视频增强",
    "PainterI2V":"Luy-PainterI2V图片转视频",
    "PainterI2VAdvanced":"Luy-PainterI2V图片转视频高级版",
    "PainterFluxImageEdit": "Luy-Flux2图像编辑",
    "PainterAudioCut":"Luy-音频裁剪节点",
    "DrawPhotoNode":"Luy-图片绘画节点",
    "ImageDesign":"Luy-图片设计节点",
    "ImageEditNode":"Luy-图片编辑节点",
    "llama_run_lite":"Luy-AI反推Lite",
    "llama_run_simple":"Luy-LlamaCpp反推(简化版)",
    "SDXLPromptPickerNode": "Luy-SDXL角色提示词",
    "LuySaveImage": "Luy-保存图片到本地",
    "LlamaCppAPINode": "Luy-LlamaCpp本地API",
    "LlamaCppAPIRefreshPrompts": "Luy-刷新提示词模板",
    "VideoRotate90": "Luy-视频旋转90度(PIL)",
    "VideoRotate90Alt": "Luy-视频旋转90度(张量)",
    "CJOpenPoseEditor": "Luy-姿态编辑节点",
    "VR360Crop": "Luy-360全景裁剪",
    "AnimaStylePickerNode": "Luy-Anima画师风格选择",
    "CharacterPickerNode": "Luy-角色Tag选择",
    "PromptBuilderNode": "Luy-Ideogram4提示词",
    "EditRegionNode": "Luy-图片区域编辑提示词",
    "ImageMerge": "Luy-图片合并",
    "Krea2StyleSemanticConditioningImproved": "Luy-Krea2风格语义条件（改进版）",
    "LuyQwen21MultiRefEncode": "Luy-Qwen2.1多图条件（latent 插槽）",
    "LocateAnythingNode": "Luy-LocateAnything 目标检测",
    "LocateAnythingCropNode": "Luy-LocateAnything 裁剪提取",
    "CJYuE2ModelLoader": "Luy-YuE2音乐模型加载",
    "CJYuE2Generate": "Luy-YuE2音乐生成",
    "CJYuE2Unload": "Luy-YuE2卸载模型",
    "CJSheetSage2Transcribe": "Luy-SheetSage2扒谱",
    "CJSheetSage2Unload": "Luy-SheetSage2卸载模型",
    "CJMusicStyleTags": "Luy-音乐风格标签",
    "CJMusicStyleReplacer": "Luy-风格标签替换",
    "CJMusicStylePreset": "Luy-预制风格标签",
    "ImageGridCrop": "Luy-图片网格裁切",
    "ImageLeftRightSwap": "Luy-图片左右互换(中线黑条)",
    "ImageTileSplit": "Luy-图片分块裁切",
    "ImageRegionPaste": "Luy-区域贴回原图（羽化）",
    "ImageTileMerge": "Luy-图片分块合并",
}

# 获取当前文件所在目录（你的CJ-Nodes目录）
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
# 定义service目录的绝对路径
SERVICE_DIR = os.path.join(CURRENT_DIR, "service")

# 关键修复1：将service目录加入Python路径，解决模块导入问题
if SERVICE_DIR not in sys.path:
    sys.path.insert(0, SERVICE_DIR)

# 递归加载指定目录下的所有节点文件
def load_nodes_from_file(file_path):
    try:
        # 生成唯一模块名，避免重复
        module_name = f"cj_nodes_{os.path.basename(file_path)[:-3]}"
        # 创建模块规范
        spec = importlib.util.spec_from_file_location(module_name, file_path)
        if spec is None or spec.loader is None:
            print(f"无法创建模块规范: {file_path}")
            return

        # 创建并加载模块
        module = importlib.util.module_from_spec(spec)

        # 关键修复：将文件所在目录及其父目录添加到sys.path，确保相对导入能工作
        file_dir = os.path.dirname(file_path)
        if file_dir not in sys.path:
            sys.path.insert(0, file_dir)

        # 同时添加service目录，确保跨目录导入能工作
        parent_of_file_dir = os.path.dirname(file_dir)
        if parent_of_file_dir not in sys.path:
            sys.path.insert(0, parent_of_file_dir)

        # 不设置__package__，让相对导入基于sys.path解析
        module.__package__ = None

        # 关键修复5：注册到 sys.modules。
        # module_from_spec + exec_module **不会**自动注册（只有 import 语句才会），
        # 而 service/ 下的节点文件之间需要按模块名互相调用（例：service/music 里
        # YuE2 与 SheetSage2 靠 sys.modules["cj_nodes_xxx"] 互相卸模型来避免 8GB 卡 OOM），
        # 不注册则那些查找永远得到 None，互斥逻辑静默失效。
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)   # 加载失败不留半成品
            raise

        # 遍历模块中的所有类并添加到映射
        for member_name in dir(module):
            member = getattr(module, member_name)
            # 关键修复3：只导入「ComfyUI有效节点类」
            # 条件：是类 + 包含节点核心属性（INPUT_TYPES/RETURN_TYPES/FUNCTION）
            if (isinstance(member, type) and
                hasattr(member, "INPUT_TYPES") and
                hasattr(member, "RETURN_TYPES") and
                hasattr(member, "FUNCTION")):

                # 关键修复4：给节点类添加RELATIVE_PYTHON_MODULE属性，避免BytesIO报错
                if not hasattr(member, "RELATIVE_PYTHON_MODULE"):
                    setattr(member, "RELATIVE_PYTHON_MODULE", module_name)

                NODE_CLASS_MAPPINGS[member_name] = member
                # 设置显示名：优先用自定义名称，没有则用Luy-类名
                display_name = CUSTOM_DISPLAY_NAMES.get(member_name, f"Luy-{member_name}")
                NODE_DISPLAY_NAME_MAPPINGS[member_name] = display_name
                #print(f"✅ 成功导入节点类: {member_name} (来自 {file_path})")

    except ImportError as e:
        print(f"❌ 加载文件 {file_path} 失败（模块缺失）: {e}")
        traceback.print_exc()  # 打印详细错误，方便定位缺失的模块
    except Exception as e:
        print(f"❌ 加载文件 {file_path} 失败: {e}")
        traceback.print_exc()

# 递归遍历目录
if os.path.exists(SERVICE_DIR):
    for root, dirs, files in os.walk(SERVICE_DIR):
        for filename in files:
            # 只处理.py文件，排除__init__.py和临时文件
            if filename.endswith(".py") and not filename.startswith("__"):
                file_path = os.path.join(root, filename)
                load_nodes_from_file(file_path)
else:
    print(f"⚠️ 警告：service目录不存在: {SERVICE_DIR}")


def reload_all_nodes():
    """热重载：重新加载 service/ 下所有节点文件，并同步到 ComfyUI 全局节点映射。
    用于"重载插件"按钮，改完节点代码后点击即可，无需重启 ComfyUI（刷新浏览器页面加载新定义）。"""
    # 清理本插件在 sys.modules 中的模块缓存（如 llama-cpp 域的 base），
    # 确保 from base import 这类顶层导入拿到的是新代码而不是启动时的旧缓存
    service_prefix = os.path.abspath(SERVICE_DIR) + os.sep
    for mod_name, mod in list(sys.modules.items()):
        mod_file = getattr(mod, "__file__", None)
        if mod_file and os.path.abspath(mod_file).startswith(service_prefix):
            del sys.modules[mod_name]

    old_keys = set(NODE_CLASS_MAPPINGS.keys())

    # 清空私有映射后重建，保证被删除文件对应的节点类不会残留
    NODE_CLASS_MAPPINGS.clear()
    NODE_DISPLAY_NAME_MAPPINGS.clear()

    for root, dirs, files in os.walk(SERVICE_DIR):
        for filename in files:
            if filename.endswith(".py") and not filename.startswith("__"):
                load_nodes_from_file(os.path.join(root, filename))

    # ComfyUI 启动时是把插件映射逐项复制进全局字典，热重载必须直接更新全局字典：
    # 删除已移除的节点，其余覆盖/新增
    removed = old_keys - set(NODE_CLASS_MAPPINGS.keys())
    for name in removed:
        comfy_nodes.NODE_CLASS_MAPPINGS.pop(name, None)
        comfy_nodes.NODE_DISPLAY_NAME_MAPPINGS.pop(name, None)
    comfy_nodes.NODE_CLASS_MAPPINGS.update(NODE_CLASS_MAPPINGS)
    comfy_nodes.NODE_DISPLAY_NAME_MAPPINGS.update(NODE_DISPLAY_NAME_MAPPINGS)
    return len(NODE_CLASS_MAPPINGS)

# 兼容ComfyUI的节点加载规范
__all__ = ['NODE_CLASS_MAPPINGS', 'NODE_DISPLAY_NAME_MAPPINGS']