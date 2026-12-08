"""本地 ComfyUI 以图生图：固定 SDXL img2img 工作流 + 纯 HTTP 调用（不引入第三方依赖）。

和 voice_impl 一样，这里是"服务适配层"：上层插件只管传源图和提示词，细节都在这个文件里。
"""

from __future__ import annotations

import io
import json
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from PIL import Image


def prepare_source(raw: bytes, comfy_input: Path, max_side: int = 1024) -> str:
    """把源图缩放后写成 png 放进 ComfyUI 的 input 目录，返回文件名。

    ComfyUI 的 LoadImage 只认自己 input 目录里的文件，所以必须先落盘。
    """
    comfy_input.mkdir(parents=True, exist_ok=True)
    name = f"img2img_{uuid.uuid4().hex[:10]}.png"
    dst = comfy_input / name
    with Image.open(io.BytesIO(raw)) as im:
        im = im.convert("RGB")
        w, h = im.size
        scale = min(1.0, float(max_side) / float(max(w, h)))
        # SDXL 对非 64 倍数的尺寸会出伪影，统一对齐到 64 的倍数
        nw, nh = int(w * scale), int(h * scale)
        nw = max(64, (nw // 64) * 64)
        nh = max(64, (nh // 64) * 64)
        if (nw, nh) != (w, h):
            im = im.resize((nw, nh), Image.LANCZOS)
        im.save(dst, "PNG")
    return name


def build_workflow(
    *,
    ckpt: str,
    prompt: str,
    negative: str,
    source_name: str,
    denoise: float,
    steps: int,
    cfg: float,
    seed: int,
    sampler: str = "dpmpp_2m",
    scheduler: str = "karras",
) -> dict[str, Any]:
    """构造 SDXL 以图生图的 API 工作流（txt 编码 → VAEEncode → KSampler(denoise) → 解码保存）。"""
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "LoadImage", "inputs": {"image": source_name}},
        "3": {"class_type": "VAEEncode", "inputs": {"pixels": ["2", 0], "vae": ["1", 2]}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["1", 1]}},
        "6": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["3", 0],
                "seed": int(seed),
                "steps": int(steps),
                "cfg": float(cfg),
                "sampler_name": sampler,
                "scheduler": scheduler,
                "denoise": float(denoise),
            },
        },
        "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["1", 2]}},
        "8": {"class_type": "SaveImage", "inputs": {"images": ["7", 0], "filename_prefix": "dyf_img2img"}},
    }


def _get_json(url: str, timeout: float = 15.0) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


def _post_json(url: str, payload: dict[str, Any], timeout: float = 30.0) -> Any:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def service_alive(base_url: str) -> bool:
    """ComfyUI 是否在线。"""
    try:
        _get_json(f"{base_url.rstrip('/')}/system_stats", timeout=5.0)
        return True
    except Exception:  # noqa: BLE001
        return False


def run_workflow(base_url: str, workflow: dict[str, Any], timeout: float = 240.0, poll: float = 1.5) -> bytes:
    """提交工作流并等结果，返回 PNG 字节。"""
    base = base_url.rstrip("/")
    prompt_id = str(_post_json(f"{base}/prompt", {"prompt": workflow}).get("prompt_id") or "")
    if not prompt_id:
        raise RuntimeError("ComfyUI 没有返回 prompt_id")

    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        time.sleep(poll)
        try:
            history = _get_json(f"{base}/history/{prompt_id}")
        except Exception:  # noqa: BLE001
            continue
        node_out = history.get(prompt_id)
        if not node_out:
            continue
        status = node_out.get("status") or {}
        if status.get("status_str") == "error":
            raise RuntimeError("ComfyUI 执行出错：" + str(status.get("messages") or "")[:200])
        for node in (node_out.get("outputs") or {}).values():
            for img in (node.get("images") or []):
                if str(img.get("type") or "output") != "output":
                    continue
                query = urllib.parse.urlencode(
                    {
                        "filename": img.get("filename", ""),
                        "subfolder": img.get("subfolder", ""),
                        "type": img.get("type", "output"),
                    }
                )
                with urllib.request.urlopen(f"{base}/view?{query}", timeout=60.0) as resp:
                    return resp.read()
    raise TimeoutError(f"ComfyUI 在 {int(timeout)} 秒内没有出图")

def build_workflow_anima(
    *,
    unet: str,
    clip_name: str,
    clip_type: str,
    vae_name: str,
    prompt: str,
    negative: str,
    source_name: str,
    denoise: float,
    steps: int,
    cfg: float,
    seed: int,
    sampler: str = "euler",
    scheduler: str = "simple",
    patch_name: str = "",
    control_strength: float = 0.9,
    canny_low: float = 0.3,
    canny_high: float = 0.7,
) -> dict[str, Any]:
    """构造 Anima（Qwen-Image 架构）以图生图工作流。

    patch_name 非空时挂上 anima-lllite-* 结构补丁，用 Canny 边缘锁住构图与姿势，
    这样 denoise 可以开到 0.7 左右大改画风而设计不变。
    """
    wf: dict[str, Any] = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip_name, "type": clip_type}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae_name}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["2", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"text": negative, "clip": ["2", 0]}},
        "6": {"class_type": "LoadImage", "inputs": {"image": source_name}},
        "7": {"class_type": "VAEEncode", "inputs": {"pixels": ["6", 0], "vae": ["3", 0]}},
    }
    model_ref: list[Any] = ["1", 0]
    if patch_name:
        wf["8"] = {"class_type": "ModelPatchLoader", "inputs": {"name": patch_name}}
        wf["9"] = {
            "class_type": "Canny",
            "inputs": {"image": ["6", 0], "low_threshold": float(canny_low), "high_threshold": float(canny_high)},
        }
        wf["10"] = {
            "class_type": "AnimaLLLiteApply",
            "inputs": {
                "model": ["1", 0],
                "model_patch": ["8", 0],
                "image": ["9", 0],
                "strength": float(control_strength),
                "start_percent": 0.0,
                "end_percent": 1.0,
            },
        }
        model_ref = ["10", 0]

    wf["11"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": model_ref,
            "positive": ["4", 0],
            "negative": ["5", 0],
            "latent_image": ["7", 0],
            "seed": int(seed),
            "steps": int(steps),
            "cfg": float(cfg),
            "sampler_name": sampler,
            "scheduler": scheduler,
            "denoise": float(denoise),
        },
    }
    wf["12"] = {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["3", 0]}}
    wf["13"] = {"class_type": "SaveImage", "inputs": {"images": ["12", 0], "filename_prefix": "dyf_img2img"}}
    return wf
