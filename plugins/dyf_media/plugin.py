# -*- coding: utf-8 -*-
"""媒体插件：语音合成（继承 VoiceMixin）+ 文生图 + HTML/SVG 截图 + 文字卡片。

合并自 dyf_voice_reply 与 dyf_imagegen。
- 语音逻辑原样保留（voice_impl.py），只管接线；
- 生图支持多模型回退（Kolors → Z-Image-Turbo → Qwen-Image），带整体时间预算；
- 截图走 Edge 无头浏览器，中文/排版 100% 可控；
- make_card 把长回答渲染成图片卡片（参考 maimai-drawpic 的 image_reply）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder, ToolParameterInfo, ToolParamType

_PLUGIN_DIR = Path(__file__).resolve().parent
_PLUGINS_ROOT = _PLUGIN_DIR.parent
for extra in (str(_PLUGIN_DIR), str(_PLUGINS_ROOT)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import dyf_shared as S  # noqa: E402
from voice_impl import VoiceMixin, VoiceReplyConfig  # noqa: E402

logger = logging.getLogger(__name__)

VERSION = "2.0.0"
CONFIG_SCHEMA = "2.0.0"
CONFIG_PATH = _PLUGIN_DIR / "config.toml"

_CJK = __import__("re").compile(r"[\u4e00-\u9fff]")
_EN_RUN = __import__("re").compile(r"[A-Za-z0-9][A-Za-z0-9 ,.'\-/:();&%+]*[A-Za-z0-9.]")


def pick_english(text: str) -> str:
    """从模型回复里挑出最像英文提示词的一段（网关模型爱加中文前言）。"""
    if not text:
        return ""
    best = ""
    for run in _EN_RUN.findall(text.replace("\n", " ")):
        run = run.strip(" .,:;-")
        if len(run) > len(best) and run.count(" ") >= 2:
            best = run
    if len(best) < 20 or _CJK.search(best):
        return ""
    return best[:400]


# ------------------------------------------------------------------ 配置


def trim_png(path: Path, pad: int = 16) -> None:
    """裁掉四周空白：内容比画布宽时靠大窗口兜住，再按实际像素裁紧。"""
    try:
        from PIL import Image, ImageChops
    except Exception:  # noqa: BLE001
        return
    try:
        with Image.open(path) as im:
            im = im.convert("RGBA")
            alpha = im.getchannel("A")
            if alpha.getextrema()[0] < 250:
                bbox = alpha.getbbox()
            else:
                rgb = im.convert("RGB")
                bg = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
                bbox = ImageChops.difference(rgb, bg).getbbox()
            if not bbox:
                return
            left, top, right, bottom = bbox
            left = max(0, left - pad)
            top = max(0, top - pad)
            right = min(im.width, right + pad)
            bottom = min(im.height, bottom + pad)
            if (right - left, bottom - top) == im.size:
                return
            out = im.crop((left, top, right, bottom))
            out.save(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[media] 裁边失败：%s", exc)


class ImageSection(PluginConfigBase):
    __ui_label__ = "文生图"

    enabled: bool = Field(default=True, description="启用文生图")
    api_base: str = Field(default="https://api.siliconflow.cn/v1", description="图片接口地址")
    api_key: str = Field(default="", description="图片接口 key")
    models: list[str] = Field(
        default_factory=lambda: ["Kwai-Kolors/Kolors", "Tongyi-MAI/Z-Image-Turbo"],
        description="模型回退链：第一个失败自动换下一个",
    )
    default_size: str = Field(default="1024x1024", description="默认尺寸")
    model_size_map: dict[str, str] = Field(
        default_factory=lambda: {"Kwai-Kolors/Kolors": "1024x1024", "Tongyi-MAI/Z-Image-Turbo": "1024x1024"},
        description="每个模型支持的尺寸（不同模型档位不同）",
    )
    steps: int = Field(default=25, ge=8, le=50, description="采样步数")
    guidance: float = Field(default=7.5, ge=1.0, le=20.0, description="guidance_scale")
    negative_prompt: str = Field(default="低质量, 模糊, 水印, 文字", description="负面提示词")
    quality_suffix: str = Field(default=", best quality, highly detailed", description="质量词")
    auto_translate: bool = Field(default=True, description="中文提示词自动译英")
    translate_base: str = Field(default="http://127.0.0.1:7863/v1", description="翻译接口地址")
    translate_key: str = Field(default="", description="翻译接口 key")
    translate_model: str = Field(default="cn:hy3", description="翻译模型")
    translate_fallbacks: list[str] = Field(
        default_factory=lambda: ["cn:minimax-m3.1-flash", "deepseek-v4.1-flash"], description="翻译回退模型"
    )


class DiagramSection(PluginConfigBase):
    __ui_label__ = "截图渲染"

    enabled: bool = Field(default=True, description="启用 HTML/SVG 截图")
    browser: str = Field(
        default="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe", description="无头浏览器路径"
    )
    width: int = Field(default=900, ge=200, le=4000, description="默认画布宽")
    height: int = Field(default=520, ge=150, le=4000, description="默认画布高")
    scale: int = Field(default=2, ge=1, le=4, description="像素密度倍数")
    background: str = Field(default="#ffffff", description="默认背景色")


class CardSection(PluginConfigBase):
    __ui_label__ = "文字卡片"

    enabled: bool = Field(default=True, description="启用文字卡片渲染")
    width: int = Field(default=880, ge=400, le=2000, description="卡片宽度")
    accent: str = Field(default="#e2607a", description="主色")
    background: str = Field(default="#fff9fb", description="卡片底色")
    max_chars: int = Field(default=2600, ge=200, le=6000, description="卡片能容纳的最大字数")


class OutputSection(PluginConfigBase):
    __ui_label__ = "产物"

    root: str = Field(default="C:/Users/YOUR_NAME/Desktop/UESTC/Agent/素材", description="产物根目录")
    auto_send: bool = Field(default=True, description="生成后自动发送")


class RetentionSection(PluginConfigBase):
    __ui_label__ = "保留策略"

    enabled: bool = Field(default=True, description="自动清理旧产物")
    max_age_days: float = Field(default=30.0, ge=0, description="保留天数")
    max_files: int = Field(default=800, ge=0, description="文件数上限")
    max_mb: int = Field(default=2048, ge=0, description="总容量上限（MB）")


class AccessSection(PluginConfigBase):
    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:1000000001"], description="允许使用生图/截图/卡片的会话；留空表示不限"
    )
    allow_in_group: bool = Field(default=True, description="是否允许在群里使用（生图默认允许，写文件的功能请关掉）")
    allow_groups: list[str] = Field(
        default_factory=lambda: ["qq:200000001"], description="允许使用的群（平台:群号）；群内调用按这个判断"
    )


class Img2ImgSection(PluginConfigBase):
    __ui_label__ = "以图生图"

    enabled: bool = Field(default=True, description="启用本地以图生图（ComfyUI）")
    engine: str = Field(default="anima", description="引擎：anima（默认，画质更好）/ sdxl（回退）")
    anima_model: str = Field(default="anima-base-v1.0.safetensors", description="Anima UNet 文件名")
    anima_clip: str = Field(default="qwen_3_06b_base.safetensors", description="Anima 文本编码器")
    anima_clip_type: str = Field(default="qwen_image", description="CLIPLoader 的 type")
    anima_vae: str = Field(default="qwen_image_vae.safetensors", description="Anima VAE")
    anima_steps: int = Field(default=22, ge=8, le=60, description="Anima 采样步数")
    anima_cfg: float = Field(default=3.5, ge=1.0, le=12.0, description="Anima CFG（3-4 最稳）")
    anima_sampler: str = Field(default="euler", description="Anima 采样器")
    anima_scheduler: str = Field(default="simple", description="Anima 调度器")
    structure_patch: str = Field(
        default="anima-lllite-lineart-1.safetensors", description="锁结构用的 llite 线稿补丁"
    )
    structure_strength: float = Field(default=1.1, ge=0.0, le=2.0, description="线稿控制强度（1.0-1.2 较稳）")
    structure_denoise: float = Field(
        default=0.55, ge=0.3, le=0.8,
        description="锁结构模式的重绘强度：0.5 保守，0.55 平衡，0.6 以上细节会糊",
    )
    canny_low: float = Field(default=0.3, ge=0.01, le=0.99, description="Canny 低阈值")
    canny_high: float = Field(default=0.7, ge=0.01, le=0.99, description="Canny 高阈值")
    base_url: str = Field(default="http://127.0.0.1:8188", description="ComfyUI 服务地址")
    comfy_input: str = Field(default="D:/AI/ComfyUI/input", description="ComfyUI 的 input 目录（源图要放这里）")
    model: str = Field(default="Illustrious-XL-v2.0.safetensors", description="SDXL 底模文件名")
    strength: float = Field(
        default=0.32,
        ge=0.1,
        le=1.0,
        description="默认重绘强度：0.32 基本保原图只换画风，0.5 会重设计，0.8 面目全非",
    )
    steps: int = Field(default=20, ge=8, le=50, description="默认采样步数")
    cfg: float = Field(default=5.5, ge=1.0, le=20.0, description="CFG（Illustrious 别太高，5-6 最稳）")
    sampler: str = Field(default="dpmpp_2m", description="采样器（dpmpp_2m 更细腻）")
    scheduler: str = Field(default="karras", description="调度器（karras 噪点更少）")
    quality_suffix: str = Field(
        default=", masterpiece, best quality, intricate details, soft lighting, depth of field",
        description="自动追加到提示词末尾的质量词",
    )
    negative_prompt: str = Field(
        default="lowres, worst quality, blurry, watermark, text, jpeg artifacts",
        description="负面提示词",
    )
    max_side: int = Field(default=1024, description="源图长边上限（超过先缩小）")
    source_ttl: int = Field(default=1800, description="聊天里最近一张图的有效期（秒）")
    timeout: int = Field(default=240, description="单张生成超时（秒）")


class MediaConfig(VoiceReplyConfig):
    """媒体插件完整配置（继承语音插件配置 + 图像相关节）。"""

    image: ImageSection = Field(default_factory=ImageSection)
    img2img: Img2ImgSection = Field(default_factory=Img2ImgSection)
    diagram: DiagramSection = Field(default_factory=DiagramSection)
    card: CardSection = Field(default_factory=CardSection)
    output: OutputSection = Field(default_factory=OutputSection)
    retention: RetentionSection = Field(default_factory=RetentionSection)
    access: AccessSection = Field(default_factory=AccessSection)


# ------------------------------------------------------------------ 插件


class MediaPlugin(VoiceMixin, MaiBotPlugin):
    """语音 + 生图 + 截图 + 卡片。"""

    config_model = MediaConfig

    def __init__(self) -> None:
        super().__init__()
        self._media_file = S.ConfigFile(CONFIG_PATH)
        self._media: dict[str, Any] = {}
        # 最近收到的图片（新→旧），供以图生图选源图
        self._img_recent: list[dict[str, Any]] = []
        # (群号或流) -> 最近一次引用/回复的消息 id
        self._reply_hint: dict[str, str] = {}

    # ----- 生命周期（先跑语音自己的加载，再加载图像配置）-----

    async def on_load(self) -> None:
        await self.voice_on_load()
        self._load(force=True)
        logger.info(
            "[media] 已加载：生图模型链=%s 截图=%s 卡片=%s",
            " → ".join(self._media["image"]["models"]) or "关闭",
            "就绪" if Path(self._media["diagram"]["browser"]).exists() else "缺失",
            self._media["card"]["enabled"],
        )

    async def on_unload(self) -> None:
        await self.voice_on_unload()
        logger.info("[media] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        await self.voice_on_config_update(scope, config_data, version)
        self._load(force=True)
        logger.info("[media] 图像配置已热更新（%s）", scope)

    # ----- 图像配置 -----

    def _load(self, force: bool = False) -> dict[str, Any]:
        raw = self._media_file.get(force)
        if not raw and self._media:
            return self._media
        im = raw.get("image") or {}
        dg = raw.get("diagram") or {}
        cd = raw.get("card") or {}
        op = raw.get("output") or {}
        rt = raw.get("retention") or {}
        ac = raw.get("access") or {}
        i2i = raw.get("img2img") or {}
        self._media = {
            "image": {
                "enabled": S.to_bool(im.get("enabled"), True),
                "api_base": str(im.get("api_base") or "https://api.siliconflow.cn/v1").rstrip("/"),
                "api_key": str(im.get("api_key") or ""),
                "models": [str(m).strip() for m in (im.get("models") or []) if str(m).strip()],
                "default_size": str(im.get("default_size") or "1024x1024"),
                "model_size_map": {str(k): str(v) for k, v in (im.get("model_size_map") or {}).items()},
                "steps": S.to_int(im.get("steps"), 25),
                "guidance": S.to_float(im.get("guidance"), 7.5),
                "negative_prompt": str(im.get("negative_prompt") or ""),
                "quality_suffix": str(im.get("quality_suffix") or ""),
                "auto_translate": S.to_bool(im.get("auto_translate"), True),
                "translate_base": str(im.get("translate_base") or "http://127.0.0.1:7863/v1").rstrip("/"),
                "translate_key": str(im.get("translate_key") or ""),
                "translate_model": str(im.get("translate_model") or "cn:hy3"),
                "translate_fallbacks": [str(x) for x in (im.get("translate_fallbacks") or []) if str(x).strip()],
            },
            "diagram": {
                "enabled": S.to_bool(dg.get("enabled"), True),
                "browser": str(dg.get("browser") or ""),
                "width": S.to_int(dg.get("width"), 900),
                "height": S.to_int(dg.get("height"), 520),
                "scale": S.to_int(dg.get("scale"), 2),
                "background": str(dg.get("background") or "#ffffff"),
            },
            "card": {
                "enabled": S.to_bool(cd.get("enabled"), True),
                "width": S.to_int(cd.get("width"), 880),
                "accent": str(cd.get("accent") or "#e2607a"),
                "background": str(cd.get("background") or "#fff9fb"),
                "max_chars": S.to_int(cd.get("max_chars"), 2600),
            },
            "output": {
                "root": str(op.get("root") or "C:/Users/YOUR_NAME/Desktop/UESTC/Agent/素材"),
                "auto_send": S.to_bool(op.get("auto_send"), True),
            },
            "retention": {
                "enabled": S.to_bool(rt.get("enabled"), True),
                "max_age_days": S.to_float(rt.get("max_age_days"), 30.0),
                "max_files": S.to_int(rt.get("max_files"), 800),
                "max_mb": S.to_int(rt.get("max_mb"), 2048),
            },
            "access": {
                "allow_users": [str(x).strip() for x in (ac.get("allow_users") or []) if str(x).strip()],
                "allow_in_group": S.to_bool(ac.get("allow_in_group"), True),
                "allow_groups": [str(x).strip() for x in (ac.get("allow_groups") or []) if str(x).strip()],
            },
            "img2img": {
                "enabled": S.to_bool(i2i.get("enabled"), True),
                "engine": str(i2i.get("engine") or "anima").lower(),
                "anima_model": str(i2i.get("anima_model") or "anima-base-v1.0.safetensors"),
                "anima_clip": str(i2i.get("anima_clip") or "qwen_3_06b_base.safetensors"),
                "anima_clip_type": str(i2i.get("anima_clip_type") or "qwen_image"),
                "anima_vae": str(i2i.get("anima_vae") or "qwen_image_vae.safetensors"),
                "anima_steps": S.to_int(i2i.get("anima_steps"), 22),
                "anima_cfg": S.to_float(i2i.get("anima_cfg"), 3.5),
                "anima_sampler": str(i2i.get("anima_sampler") or "euler"),
                "anima_scheduler": str(i2i.get("anima_scheduler") or "simple"),
                "structure_patch": str(i2i.get("structure_patch") or "anima-lllite-lineart-1.safetensors"),
                "structure_strength": S.to_float(i2i.get("structure_strength"), 1.1),
                "structure_denoise": S.to_float(i2i.get("structure_denoise"), 0.55),
                "canny_low": S.to_float(i2i.get("canny_low"), 0.3),
                "canny_high": S.to_float(i2i.get("canny_high"), 0.7),
                "base_url": str(i2i.get("base_url") or "http://127.0.0.1:8188").rstrip("/"),
                "comfy_input": str(i2i.get("comfy_input") or "D:/AI/ComfyUI/input"),
                "model": str(i2i.get("model") or "Illustrious-XL-v2.0.safetensors"),
                "strength": S.to_float(i2i.get("strength"), 0.32),
                "steps": S.to_int(i2i.get("steps"), 20),
                "cfg": S.to_float(i2i.get("cfg"), 5.5),
                "sampler": str(i2i.get("sampler") or "dpmpp_2m"),
                "scheduler": str(i2i.get("scheduler") or "karras"),
                "quality_suffix": str(i2i.get("quality_suffix") or ""),
                "negative_prompt": str(i2i.get("negative_prompt") or ""),
                "max_side": S.to_int(i2i.get("max_side"), 1024),
                "source_ttl": S.to_int(i2i.get("source_ttl"), 1800),
                "timeout": S.to_int(i2i.get("timeout"), 240),
            },
        }
        return self._media

    def _prune(self) -> None:
        rt = self._media["retention"]
        if not rt["enabled"]:
            return
        try:
            S.prune(
                Path(self._media["output"]["root"]),
                max_age_days=rt["max_age_days"],
                max_files=rt["max_files"],
                max_bytes=rt["max_mb"] * 1024 * 1024,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[media] 保留策略失败：%s", exc)

    def _check_access(self, kwargs: dict[str, Any]) -> S.AccessDecision:
        ac = self._media["access"]
        logger.info(
            "[media] 权限判断 platform=%s user=%s group=%s",
            kwargs.get("platform"), kwargs.get("user_id"), kwargs.get("group_id"),
        )
        return S.evaluate_access(
            platform=str(kwargs.get("platform") or "qq"),
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            allow_users=ac["allow_users"],
            allow_in_group=ac["allow_in_group"],
            enabled=True,
            allow_groups=ac.get("allow_groups") or [],
        )

    # ----- 翻译 -----

    def _call_translate(self, model: str, text: str, key: str, base: str) -> str:
        im = self._media["image"]
        body = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a translation function inside a text-to-image pipeline. Convert the user's "
                        "Chinese scene description into ONE line of English, comma-separated image prompt. "
                        "Keep subject, count, action, scene, light, style and colors. Output only that line."
                    ),
                },
                {"role": "user", "content": text},
            ],
            "temperature": 0.2,
            "max_tokens": 900,
        }
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        return str(data["choices"][0]["message"].get("content") or "")

    def _translate(self, text: str) -> str:
        im = self._media["image"]
        key = im["translate_key"] or im["api_key"]
        if not key:
            return text
        for model in [im["translate_model"]] + im["translate_fallbacks"]:
            try:
                out = self._call_translate(model, text, key, im["translate_base"])
            except Exception as exc:  # noqa: BLE001
                logger.warning("[media] 翻译模型 %s 失败：%s", model, exc)
                continue
            clean = pick_english(out)
            if clean:
                logger.info("[media] 译英（%s）：%s", model, clean[:90])
                return clean
        logger.warning("[media] 所有翻译模型都没给出干净英文，退回原文")
        return text

    # ----- 生图（多模型回退）-----

    def _generate_one(self, model: str, prompt: str, size: str, dest: Path, timeout: float) -> dict[str, Any]:
        im = self._media["image"]
        body = {
            "model": model,
            "prompt": prompt,
            "negative_prompt": im["negative_prompt"],
            "image_size": size,
            "batch_size": 1,
            "num_inference_steps": im["steps"],
            "guidance_scale": im["guidance"],
        }
        req = urllib.request.Request(
            f"{im['api_base']}/images/generations",
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {im['api_key']}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        images = data.get("images") or data.get("data") or []
        if not images:
            raise RuntimeError("接口没返回图片")
        url = images[0].get("url") or ""
        if not url and images[0].get("b64_json"):
            import base64

            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(base64.b64decode(images[0]["b64_json"]))
            return {"model": model, "url": ""}
        if not url:
            raise RuntimeError("接口没返回图片地址")
        dl = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        dest.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(dl, timeout=120) as resp, dest.open("wb") as handle:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
        return {"model": model, "url": url, "inference": (data.get("timings") or {}).get("inference")}

    def _generate_with_fallback(self, prompt: str, size: str, dest: Path, budget: S.TimeBudget) -> dict[str, Any]:
        im = self._media["image"]
        if not im["api_key"]:
            raise RuntimeError("没配置 image.api_key")
        errors: list[str] = []
        for model in im["models"]:
            if not budget.can_start(20):
                raise RuntimeError(f"时间预算不足，未尝试 {model}（已试：{'; '.join(errors) or '无'}）")
            use_size = im["model_size_map"].get(model) or (size or im["default_size"])
            try:
                logger.info("[media] 生图尝试 %s（%s，剩余预算 %.0fs）", model, use_size, budget.remaining)
                return self._generate_one(model, prompt, use_size, dest, budget.stage_timeout(150))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model}: {exc}")
                logger.warning("[media] 模型 %s 失败：%s", model, exc)
        raise RuntimeError("所有模型都失败：" + "; ".join(errors))

    @Tool(
        "make_image",
        description=(
            "文生图：画插画、头像、氛围图、封面底图、照片感画面（免费模型，失败会自动换模型重试）。"
            "**图上要出现准确中文/数字时不要用它**，那种用 make_diagram。"
        ),
        brief_description="文生图画一张图（插画/写实）",
        parameters=[
            ToolParameterInfo(
                name="prompt", param_type=ToolParamType.STRING,
                description="画面描述（中文可以，会自动译成英文）：主体、动作、场景、光线、风格、色调",
            ),
            ToolParameterInfo(
                name="size", param_type=ToolParamType.STRING,
                description="尺寸，如 1024x1024 / 768x1024 / 1024x768，默认 1024x1024",
            ),
        ],
        timeout_ms=180000,
    )
    async def tool_make_image(self, prompt: str = "", size: str = "", **kwargs: Any) -> str:
        self._load()
        im = self._media["image"]
        if not im["enabled"]:
            return "文生图已关闭。"
        decision = self._check_access(kwargs)
        if not decision.allowed:
            return decision.message or "这个功能不能给你用。"
        text = (prompt or "").strip()
        if not text:
            return "缺少画面描述。"

        budget = S.TimeBudget(total_seconds=180.0, host_margin=25.0)
        final_prompt = text
        if im["auto_translate"] and _CJK.search(text):
            final_prompt = await asyncio.to_thread(self._translate, text)
        if im["quality_suffix"]:
            final_prompt += im["quality_suffix"]

        from dyf_shared import safe_name

        dest = S.artifacts_dir(self._media["output"]["root"], "生图", text) / f"{safe_name(text)}.png"
        try:
            meta = await asyncio.to_thread(self._generate_with_fallback, final_prompt, size, dest, budget)
        except Exception as exc:  # noqa: BLE001
            return f"生图失败：{exc}"
        self._prune()
        logger.info("[media] 生图完成 %s（模型 %s）", dest.name, meta.get("model"))
        return await S.deliver(
            self.ctx, dest, "image/png",
            auto_send=self._media["output"]["auto_send"],
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            platform=str(kwargs.get("platform") or "qq"),
        )

    # ----- 截图 / 卡片 -----

    def _render(self, markup: str, width: int, height: int, dest: Path, *, wrap_style: str = "") -> None:
        dg = self._media["diagram"]
        browser = Path(dg["browser"])
        if not browser.exists():
            raise RuntimeError(f"找不到浏览器：{browser}")
        body = markup.strip()
        if body.lower().startswith("<svg"):
            html = (
                f"<!doctype html><html><head><meta charset='utf-8'>"
                f"<style>html,body{{margin:0;padding:0;background:{dg['background']}}}</style></head>"
                f"<body>{body}</body></html>"
            )
        elif body.lower().startswith("<!doctype") or body.lower().startswith("<html"):
            html = body
        else:
            style = wrap_style or (
                f"html,body{{margin:0;padding:24px;background:{dg['background']};"
                "font-family:'Microsoft YaHei','PingFang SC',sans-serif;color:#222}"
            )
            html = (
                f"<!doctype html><html><head><meta charset='utf-8'><style>{style}</style></head>"
                f"<body>{body}</body></html>"
            )
        with tempfile.TemporaryDirectory() as tmp:
            html_path = Path(tmp) / "page.html"
            html_path.write_text(html, encoding="utf-8")
            png = Path(tmp) / "shot.png"
            # 窗口给足（内容常比设定宽度宽很多），截完再按实际像素裁紧
            win_w = max(width, 900) + 900
            win_h = max(height, 520) + 700
            args = [
                str(browser), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                "--default-background-color=00000000",
                f"--force-device-scale-factor={dg['scale']}",
                f"--window-size={win_w},{win_h}", f"--screenshot={png}", html_path.as_uri(),
            ]
            proc = subprocess.run(args, capture_output=True, timeout=90, check=False)
            if not png.exists():
                raise RuntimeError("截图失败：" + (proc.stderr or b"").decode("utf-8", "replace")[:200])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(png.read_bytes())
            trim_png(dest)

    @Tool(
        "make_diagram",
        description=(
            "把 HTML 或 SVG 渲染成 PNG 发出去。**图上要准确显示中文/数字时必须用它**：流程图、架构图、"
            "时间轴、对比图、思维导图、排行榜、公式图。传 HTML 片段或整页，或纯 <svg> 源码。"
        ),
        brief_description="HTML/SVG 画成 PNG（适合带中文的示意图）",
        parameters=[
            ToolParameterInfo(name="markup", param_type=ToolParamType.STRING, description="HTML 片段/整页，或 <svg> 源码"),
            ToolParameterInfo(name="width", param_type=ToolParamType.INTEGER, description="画布宽（默认 900）"),
            ToolParameterInfo(name="height", param_type=ToolParamType.INTEGER, description="画布高（默认 520）"),
            ToolParameterInfo(name="name", param_type=ToolParamType.STRING, description="主题（用于文件名），可留空"),
        ],
        timeout_ms=90000,
    )
    async def tool_make_diagram(
        self, markup: str = "", width: int = 0, height: int = 0, name: str = "", **kwargs: Any
    ) -> str:
        self._load()
        dg = self._media["diagram"]
        if not dg["enabled"]:
            return "截图功能已关闭。"
        if not (markup or "").strip():
            return "缺少 HTML/SVG 内容。"
        w = int(width) if width and int(width) >= 200 else dg["width"]
        h = int(height) if height and int(height) >= 150 else dg["height"]
        from dyf_shared import safe_name

        topic = (name or "").strip() or "示意图"
        dest = S.artifacts_dir(self._media["output"]["root"], "画图", topic) / f"{safe_name(topic)}.png"
        try:
            await asyncio.to_thread(self._render, markup, w, h, dest)
        except Exception as exc:  # noqa: BLE001
            return f"渲染失败：{exc}"
        self._prune()
        logger.info("[media] 截图完成 %s（%dx%d）", dest.name, w, h)
        return await S.deliver(
            self.ctx, dest, "image/png",
            auto_send=self._media["output"]["auto_send"],
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            platform=str(kwargs.get("platform") or "qq"),
        )

    @Tool(
        "make_card",
        description=(
            "把一段文字渲染成好看的图片卡片发出去。适合：长回答太长、要在群里展示结论、"
            "做通知/清单/要点卡片。传标题 + 正文（支持 `- ` 列表和 `**加粗**` 风格的分行文本）。"
        ),
        brief_description="把文字渲染成图片卡片",
        parameters=[
            ToolParameterInfo(name="title", param_type=ToolParamType.STRING, description="卡片标题"),
            ToolParameterInfo(name="body", param_type=ToolParamType.STRING, description="正文（可按行书写，`- ` 开头为列表项）"),
        ],
        timeout_ms=90000,
    )
    async def tool_make_card(self, title: str = "", body: str = "", **kwargs: Any) -> str:
        self._load()
        cd = self._media["card"]
        if not cd["enabled"]:
            return "卡片功能已关闭。"
        text = S.clean_text(body, cd["max_chars"])
        if not title.strip() and not text.strip():
            return "标题和正文都是空的。"
        width = cd["width"]

        def span(line: str) -> str:
            line = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            while "**" in line:
                line = line.replace("**", "<b>", 1)
                if "**" in line:
                    line = line.replace("**", "</b>", 1)
                else:
                    line += "</b>"
            return line

        rows = []
        for raw in text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                rows.append("<div style='height:10px'></div>")
            elif line.lstrip().startswith(("- ", "* ", "• ")):
                rows.append(
                    f"<div class='li'><span class='dot'></span><span>{span(line.lstrip()[2:])}</span></div>"
                )
            elif line.startswith("#"):
                rows.append(f"<div class='h'>{span(line.lstrip('# ').strip())}</div>")
            else:
                rows.append(f"<div class='p'>{span(line)}</div>")

        html = f"""
<div class="card">
  <div class="bar"></div>
  <div class="inner">
    <div class="title">{span(title or '要点')}</div>
    <div class="body">{''.join(rows)}</div>
    <div class="foot">麦麦 · {datetime.now().strftime('%Y-%m-%d %H:%M')}</div>
  </div>
</div>
"""
        style = f"""
html,body{{margin:0;padding:0;background:transparent}}
body{{padding:20px;font-family:'Microsoft YaHei','PingFang SC',sans-serif;color:#33302e}}
.card{{width:{width - 40}px;background:{cd['background']};border-radius:22px;overflow:hidden;
  box-shadow:0 10px 30px rgba(0,0,0,.10);border:1px solid #f0dfe4}}
.bar{{height:8px;background:linear-gradient(90deg,{cd['accent']},#f7b3c2)}}
.inner{{padding:26px 30px 18px}}
.title{{font-size:26px;font-weight:700;color:{cd['accent']};margin-bottom:14px;letter-spacing:.5px}}
.body{{font-size:17px;line-height:1.85}}
.p{{margin:0 0 6px}}
.h{{margin:12px 0 6px;font-size:19px;font-weight:700}}
.li{{display:flex;gap:10px;margin:0 0 7px;align-items:flex-start}}
.dot{{width:7px;height:7px;border-radius:50%;background:{cd['accent']};margin-top:11px;flex:0 0 auto}}
.foot{{margin-top:18px;padding-top:12px;border-top:1px dashed #ecd6dc;font-size:13px;color:#b09aa0;text-align:right}}
"""
        # 估算高度：按每行可容纳的中文字数换行累计，避免底部大片留白
        per_line = max(10, int((width - 110) / 17))
        lines = 0
        for raw_line in text.splitlines():
            n = len(raw_line.strip())
            lines += max(1, -(-n // per_line)) if n else 0
        height = int(
            min(4000, max(300, 8 + 26 * 2 + 44 + lines * 32 + text.count("\n") // 3 * 10 + 78))
        )
        from dyf_shared import safe_name

        topic = (title or "卡片").strip()
        dest = S.artifacts_dir(self._media["output"]["root"], "卡片", topic) / f"{safe_name(topic)}.png"
        try:
            await asyncio.to_thread(self._render, html, width, height, dest, wrap_style=style)
        except Exception as exc:  # noqa: BLE001
            return f"卡片渲染失败：{exc}"
        self._prune()
        logger.info("[media] 卡片完成 %s（%dx%d）", dest.name, width, height)
        return await S.deliver(
            self.ctx, dest, "image/png",
            auto_send=self._media["output"]["auto_send"],
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            platform=str(kwargs.get("platform") or "qq"),
        )


    # ----- 以图生图 -----

    @HookHandler(
        "chat.receive.after_process",
        name="media_cache_inbound_image",
        description="缓存会话里最近收到的图片，供以图生图取用",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=8000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_receive_cache_image(self, message: Any = None, **kwargs: Any) -> None:
        try:
            raw = S.unpack_message(message)
            if not raw:
                return None
            stream = str(raw.get("session_id") or "")
            if not stream:
                return None
            info = raw.get("message_info") or {}
            ginfo = (info.get("group_info") or {}) if isinstance(info, dict) else {}
            uinfo = (info.get("user_info") or {}) if isinstance(info, dict) else {}
            message_id = str((info or {}).get("message_id") or raw.get("message_id") or "")
            group_id = str((ginfo or {}).get("group_id") or "")
            user_id = str((uinfo or {}).get("user_id") or "")
            hint_key = group_id or stream

            # 记下这条消息引用/回复的目标，供"引用谁的图画谁"
            for seg in S.segments_of(raw):
                if not isinstance(seg, dict):
                    continue
                if str(seg.get("type") or "") not in ("reply", "quote"):
                    continue
                data = seg.get("data")
                rid = ""
                if isinstance(data, dict):
                    rid = str(data.get("id") or data.get("message_id") or data.get("msg_id") or "")
                elif data:
                    rid = str(data)
                if rid:
                    self._reply_hint[hint_key] = rid
                    logger.info("[media] 收到引用 reply_id=%s key=%s", rid[:12], hint_key[:10])
                break

            for seg in S.segments_of(raw):
                if not isinstance(seg, dict):
                    continue
                if str(seg.get("type") or "") not in ("image", "picture"):
                    continue
                b64 = str(seg.get("binary_data_base64") or "").strip()
                if not b64:
                    data = seg.get("data")
                    if isinstance(data, dict):
                        b64 = str(data.get("base64") or data.get("binary_data_base64") or "").strip()
                if b64:
                    entry = {
                        "ts": time.time(),
                        "b64": b64,
                        "stream": stream,
                        "group_id": group_id,
                        "user_id": user_id,
                        "message_id": message_id,
                    }
                    # 同一条消息重复入站时只保留一份
                    self._img_recent = [
                        e for e in self._img_recent
                        if not (message_id and e.get("message_id") == message_id)
                    ]
                    self._img_recent.insert(0, entry)
                    del self._img_recent[8:]
                    logger.info(
                        "[media] 记住图片 stream=%s group=%s user=%s msg=%s bytes=%d 缓存=%d",
                        stream[:8], group_id, user_id, message_id[:10], len(b64),
                        len(self._img_recent),
                    )
                    break
        except Exception as exc:  # noqa: BLE001
            logger.debug("[media] 缓存入站图片失败: %s", exc)
        return None

    def _pick_source(
        self, raw_source: str, stream_id: str, group_id: str = "", user_id: str = ""
    ) -> tuple[bytes | None, str]:
        """取源图：显式路径/base64 优先，否则用会话缓存里最近一张。"""
        import base64 as _b64

        src = (raw_source or "").strip()
        if src:
            p = Path(src)
            if p.is_file():
                return p.read_bytes(), f"文件 {p.name}"
            try:
                return _b64.b64decode(src, validate=True), "直接给的 base64"
            except Exception:  # noqa: BLE001
                return None, f"源图既不是存在的文件也不是 base64：{src[:60]}"

        import base64 as _b64

        ttl = int(self._media.get("img2img", {}).get("source_ttl") or 1800)
        now = time.time()
        fresh = [e for e in self._img_recent if now - float(e.get("ts") or 0) <= ttl]
        if not fresh:
            logger.info(
                "[media] 源图查找失败 stream=%s group=%s user=%s 缓存条目=0",
                stream_id[:8], group_id, user_id,
            )
            return None, ""

        def _hit(entry: dict[str, Any], how: str) -> tuple[bytes, str]:
            age = int(now - float(entry.get("ts") or now))
            return _b64.b64decode(entry["b64"]), f"{how} {age} 秒前那张图"

        # ① 引用了某条消息 → 用那条消息里的图（谁引用谁的图就画谁的）
        hint_key = group_id or stream_id
        reply_id = self._reply_hint.get(hint_key) or ""
        if reply_id:
            for e in fresh:
                if str(e.get("message_id") or "") == reply_id:
                    _log_hint = "引用消息里"
                    self._reply_hint.pop(hint_key, None)
                    return _hit(e, _log_hint)

        # ② 当前流里最新的
        for e in fresh:
            if str(e.get("stream") or "") == stream_id:
                return _hit(e, "当前会话")

        # ③ 群里最新的（入站 stream 与按群号反查的 stream 不是同一个）
        if group_id:
            for e in fresh:
                if str(e.get("group_id") or "") == group_id:
                    return _hit(e, "群里")

        # ④ 私聊按用户号
        if user_id:
            for e in fresh:
                if str(e.get("user_id") or "") == user_id:
                    return _hit(e, "你最近发的")

        logger.info(
            "[media] 源图查找失败 stream=%s group=%s user=%s 缓存条目=%d",
            stream_id[:8], group_id, user_id, len(fresh),
        )
        return None, ""

    @Tool(
        "img2img",
        description=(
            "以图生图（本地重绘，约 20-40 秒）：把聊天里的一张图按描述改成另一种风格或画面。"
            "用户说「把这张图改成水彩/赛博朋克/线稿」「照着这张重画」「这个画风换一下」时用它。"
            "不传 source 就用当前会话里最近一张图。\n"
            "**prompt 必须用英文关键词（danbooru/tag 风格），不要写中文句子**——底模是 SDXL，看不懂中文。\n"
            "**只写「画风 + 光线 + 质感 + 氛围」，绝对不要描述图里已有的服装、发型、角色长相、姿势**——"
            "写了模型就会重新设计，把原设计改掉（最常见的翻车原因）。\n"
            "例：soft pastel anime illustration, delicate watercolor shading, gentle rim light, cinematic。\n"
            "强度默认 0.32（基本保原图）；用户明确说「大改风格」才用 0.5 以上。\n"
            "**用户要求「换个完全不同的画风但设计/构图/姿势不能变」时，传 mode=\"structure\"**——"
            "会挂线稿结构控制，默认强度 0.55（画风明显变化但设计保留）；"
            "想更彻底可传 strength 0.6，想更保守传 0.45。"
        ),
        brief_description="把聊天里的图重绘成另一种风格",
        parameters=[
            ToolParameterInfo(
                name="prompt", param_type=ToolParamType.STRING,
                description=(
                    "英文关键词串：只写风格/光照/材质/氛围，至少 4-6 个词。"
                    "禁止描述服装、发型、角色细节（否则会重设计）"
                ),
            ),
            ToolParameterInfo(
                name="strength", param_type=ToolParamType.FLOAT,
                description=(
                    "重绘强度 0.2-0.9，默认 0.32（保原图）。"
                    "角色设计图/服装细节多时不超过 0.4；纯风景可 0.5-0.6"
                ),
            ),
            ToolParameterInfo(
                name="steps", param_type=ToolParamType.INTEGER,
                description="采样步数，默认 20；越高越细但更慢",
            ),
            ToolParameterInfo(
                name="mode", param_type=ToolParamType.STRING,
                description=(
                    "留空为普通模式（保原图只换画风）。"
                    "填 structure 表示「大改画风但锁住构图/姿势/设计」，用于风格彻底替换"
                ),
            ),
            ToolParameterInfo(
                name="source", param_type=ToolParamType.STRING,
                description="可选：源图路径或 base64；留空则用当前会话里最近一张图",
            ),
        ],
        timeout_ms=300000,
    )
    async def tool_img2img(
        self, prompt: str = "", strength: float = 0.0, steps: int = 0,
        source: str = "", mode: str = "", **kwargs: Any
    ) -> str:
        self._load()
        cfg = self._media["img2img"]
        if not cfg["enabled"]:
            return "以图生图已关闭。"
        decision = self._check_access(kwargs)
        if not decision.allowed:
            return decision.message or "这个功能不能给你用。"

        text = (prompt or "").strip()
        if not text:
            return "缺少描述：想把它改成什么样？"

        stream_id = await S.resolve_stream_id(
            self.ctx,
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            platform=str(kwargs.get("platform") or "qq"),
        )
        raw_bytes, how = self._pick_source(
            source, stream_id,
            group_id=str(kwargs.get("group_id") or ""),
            user_id=str(kwargs.get("user_id") or ""),
        )
        if raw_bytes is None:
            if how:
                return how
            return "没找到可用的源图：先发一张图，或者右键引用一张图再说。"

        denoise = float(strength) if float(strength or 0) > 0 else cfg["strength"]
        denoise = max(0.1, min(1.0, denoise))
        n_steps = int(steps) if int(steps or 0) > 0 else cfg["steps"]

        import img2img_impl as I2I

        if not I2I.service_alive(cfg["base_url"]):
            return f"ComfyUI 没在跑（{cfg['base_url']}），先启动它再试。"

        from dyf_shared import safe_name

        topic = f"{text[:24]}"
        dest = S.artifacts_dir(self._media["output"]["root"], "图生图", topic) / f"{safe_name(topic)}.png"
        started = time.time()
        try:
            src_name = await asyncio.to_thread(
                I2I.prepare_source, raw_bytes, Path(cfg["comfy_input"]), cfg["max_side"]
            )
            seed = int(time.time()) % 2147483647
            keep_structure = str(mode or "").strip().lower() in ("structure", "keep", "lineart")
            if cfg["engine"] == "anima":
                if keep_structure:
                    base = float(strength) if float(strength or 0) > 0 else cfg["structure_denoise"]
                    wf_denoise = max(0.35, min(0.70, base))
                else:
                    wf_denoise = denoise
                workflow = I2I.build_workflow_anima(
                    unet=cfg["anima_model"],
                    clip_name=cfg["anima_clip"],
                    clip_type=cfg["anima_clip_type"],
                    vae_name=cfg["anima_vae"],
                    prompt=text + cfg["quality_suffix"],
                    negative=cfg["negative_prompt"],
                    source_name=src_name,
                    denoise=wf_denoise,
                    steps=cfg["anima_steps"],
                    cfg=cfg["anima_cfg"],
                    seed=seed,
                    sampler=cfg["anima_sampler"],
                    scheduler=cfg["anima_scheduler"],
                    patch_name=cfg["structure_patch"] if keep_structure else "",
                    control_strength=cfg["structure_strength"],
                    canny_low=cfg["canny_low"],
                    canny_high=cfg["canny_high"],
                )
                n_steps = cfg["anima_steps"]
                denoise = wf_denoise
            else:
                workflow = I2I.build_workflow(
                    ckpt=cfg["model"],
                    prompt=text + cfg["quality_suffix"],
                    negative=cfg["negative_prompt"],
                    source_name=src_name,
                    denoise=denoise,
                    steps=n_steps,
                    cfg=cfg["cfg"],
                    seed=seed,
                    sampler=cfg["sampler"],
                    scheduler=cfg["scheduler"],
                )
            png = await asyncio.to_thread(
                I2I.run_workflow, cfg["base_url"], workflow, float(cfg["timeout"])
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[media] 以图生图失败: %s", exc)
            return f"以图生图失败：{exc}"

        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(png)
        self._prune()
        logger.info(
            "[media] 以图生图完成 %s（引擎=%s 模式=%s 源=%s 强度=%.2f %d步 %.1fs）",
            dest.name, cfg["engine"], "锁结构" if keep_structure else "普通",
            how, denoise, n_steps, time.time() - started,
        )
        return await S.deliver(
            self.ctx, dest, "image/png",
            auto_send=self._media["output"]["auto_send"],
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
            platform=str(kwargs.get("platform") or "qq"),
        )



def create_plugin() -> MediaPlugin:
    return MediaPlugin()
