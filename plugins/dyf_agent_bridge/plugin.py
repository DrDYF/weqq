# -*- coding: utf-8 -*-
"""Agent 桥接插件：给麦麦一个 `run_agent_task` 工具，内部调用 dsh headless 干活。

设计要点（为什么不是 ACP 常驻）：
- 一次性子进程：任务完就退出，不占内存、不抢普通聊天；
- 只有白名单用户（主人私聊）能调，群里一律拒绝；
- 工作目录固定在 `UESTC/Agent`，超时强杀，输出截断后才交给模型；
- 模型路由走本机网关（`dsh_patch.yml` 里的 provider 覆盖），key 从配置读。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from maibot_sdk import Command, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder, ToolParamType, ToolParameterInfo

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dyf_shared as S  # noqa: E402

logger = logging.getLogger(__name__)

PLUGIN_VERSION = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0.0"

_PLUGIN_DIR = Path(__file__).resolve().parent
_CONFIG_PATH = _PLUGIN_DIR / "config.toml"

def _parse_duration(text: str, default: int) -> int:
    """从聊天里解析「最多 20 分钟 / 给你半小时 / 1 小时」，上限 30 分钟。"""
    import re as _re

    m = _re.search(r"(\d+)\s*分钟", text)
    if m:
        return max(60, min(1800, int(m.group(1)) * 60))
    m = _re.search(r"(\d+(\.\d+)?)\s*小时", text)
    if m:
        return max(60, min(1800, int(float(m.group(1)) * 3600)))
    if "半小时" in text:
        return 1800
    return default


_SKIP_DIRS = {"__pycache__", ".git", "node_modules", "skills"}


def _snapshot(root: Path) -> dict[str, tuple[float, int]]:
    """记录工作区文件的 (mtime, size)，用于任务结束后找出新增/改动的产物。"""
    snap: dict[str, tuple[float, int]] = {}
    if not root.is_dir():
        return snap
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        try:
            st = path.stat()
            snap[str(path)] = (st.st_mtime, st.st_size)
        except OSError:
            continue
    return snap


def _diff_snapshot(before: dict[str, tuple[float, int]], after: dict[str, tuple[float, int]]) -> list[Path]:
    changed = [Path(p) for p, sig in after.items() if before.get(p) != sig]
    changed.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return changed


_TASK_PREAMBLE = """你是替 QQ 用户干活的编程/文档助手，工作目录就是 Agent 根目录（当前目录）。

硬性要求：
1. 一切产物写入分类子目录：文档/、表格/、演示/、代码/、素材/、_草稿/；每份产物建一个 `YYYYMMDD-主题` 子目录，
   里面放成品 + 源文件 + 简短 README.md。
2. 不要修改当前目录之外的任何文件（尤其是上级目录的 我.md、_蒸馏/）。
3. 需要生成 Word/Excel/PPT 时优先用 python（python-docx / openpyxl / python-pptx）生成真文件。
4. 完成后用不超过 3 行中文说明：做了什么、产物在哪个相对路径。
5. 【敏感排除】任何打包/导出/复制任务，必须排除：`_edge_profile`、`记忆/`、`我.md`、`.git/`、`_草稿/inbox`，绝不把这些打进压缩包或复制出去。
6. 需要长时间任务时，每完成一个阶段输出一行 `[步骤] …`，便于我转述进度。
7. 【产物归档】产物必须放在 `分类/YYYYMMDD-主题/` 下（分类取：文档/表格/演示/代码/素材/_草稿），不要直接丢在 Agent 根目录。
8. 【禁止重复产物】同一个文件只生成一份，不要为了“保险”在上级目录或别处再复制一份；发送失败时最多换一次路径，不要建备份。
5. 失败就说清失败原因，不要编造成功。

任务：
"""


def _to_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y"}
    return default


class RunSection(PluginConfigBase):
    """运行参数。"""

    __ui_label__ = "运行"

    dsh_exe: str = Field(
        default="D:/DeepSeek Harness/DeepSeek Harness.exe",
        description="DeepSeek Harness 主程序（ELECTRON_RUN_AS_NODE=1 当 node 用，无窗口）",
    )
    dsh_cli: str = Field(
        default="D:/DeepSeek Harness/resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js",
        description="dsh CLI 脚本路径（cli.js）",
    )
    dsh_patch: str = Field(
        default=str(_PLUGIN_DIR / "dsh_patch.yml"), description="provider 覆盖文件（指向本机网关）"
    )
    profile: str = Field(default="headless", description="dsh 画像：headless 表示跑完就退出")
    api_key: str = Field(default="", description="模型 key（会以 DSH_LLM_KEY 注入子进程）")
    cwd: str = Field(default="C:/Users/Dr_DYF/Desktop/UESTC/Agent", description="子进程工作目录")
    timeout_sec: int = Field(default=150, ge=30, le=900, description="单次任务超时（秒）")
    max_output_chars: int = Field(default=1500, ge=200, le=6000, description="返回给模型的输出上限")
    enabled: bool = Field(default=True, description="总开关")


class AccessSection(PluginConfigBase):
    """谁能用。"""

    __ui_label__ = "权限"

    allow_users: list[str] = Field(
        default_factory=lambda: ["qq:1000000001"], description="允许调用的会话归属（qq:<QQ号>）"
    )
    allow_in_group: bool = Field(default=False, description="是否允许在群里调用（默认禁止）")


class PluginMetaSection(PluginConfigBase):
    """插件元信息（宿主强制要求 [plugin].config_version）。"""

    __ui_label__ = "插件信息"

    config_version: str = Field(default=CONFIG_SCHEMA_VERSION, description="配置结构版本")
    enabled: bool = Field(default=True, description="插件开关")


class BridgeConfig(PluginConfigBase):
    """配置模型。"""

    plugin: PluginMetaSection = Field(default_factory=PluginMetaSection)
    run: RunSection = Field(default_factory=RunSection)
    access: AccessSection = Field(default_factory=AccessSection)


class AgentBridgePlugin(MaiBotPlugin):
    """Agent 桥接插件。"""

    config_model = BridgeConfig

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = {}
        # 「启用完全权限」口令：仅本人私聊，解锁 30 分钟
        self._unlock_until: float = 0.0
        self._worker: Any = None
        # chat_id -> [(时间戳, 描述)]：记录本插件实际发出的内容，用于抑制“自我否认”
        self._sent_log: dict[str, list[tuple[float, str]]] = {}
        self._mtime: float = -1.0

    # ----- 生命周期 -----

    async def on_load(self) -> None:
        self._load_config(force=True)
        logger.info(
            "[agent_bridge] 已加载：cwd=%s timeout=%ss key=%s",
            self._cfg["run"]["cwd"],
            self._cfg["run"]["timeout_sec"],
            "已配置" if self._cfg["run"]["api_key"] else "缺失",
        )
        try:
            self._ensure_worker()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_bridge] 后台循环启动失败：%s", exc)

    async def on_unload(self) -> None:
        for attr in ("_worker",):
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
        logger.info("[agent_bridge] 已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data, version
        logger.info("[agent_bridge] 配置热更新（%s）", scope)
        self._load_config(force=True)

    def _load_config(self, force: bool = False) -> dict[str, Any]:
        try:
            mtime = _CONFIG_PATH.stat().st_mtime
        except OSError:
            return self._cfg
        if not force and mtime == self._mtime:
            return self._cfg
        try:
            import tomllib

            with _CONFIG_PATH.open("rb") as handle:
                raw = tomllib.load(handle)
        except Exception as exc:  # noqa: BLE001
            logger.error("[agent_bridge] 读取配置失败：%s", exc)
            return self._cfg
        run = raw.get("run") or {}
        access = raw.get("access") or {}
        self._cfg = {
            "run": {
                "dsh_exe": str(run.get("dsh_exe") or "").strip(),
                "dsh_cli": str(run.get("dsh_cli") or "").strip(),
                "dsh_patch": str(run.get("dsh_patch") or (_PLUGIN_DIR / "dsh_patch.yml")).strip(),
                "profile": str(run.get("profile") or "headless").strip(),
                "api_key": str(run.get("api_key") or "").strip(),
                "cwd": str(run.get("cwd") or "").strip(),
                "timeout_sec": int(run.get("timeout_sec") or 150),
                "max_output_chars": int(run.get("max_output_chars") or 1500),
                "auto_send_files": _to_bool(run.get("auto_send_files"), True),
                "auto_send_max_mb": int(run.get("auto_send_max_mb") or 20),
                "full_access": _to_bool(run.get("full_access"), False),
                "task_dir": str(run.get("task_dir") or "C:/Users/Dr_DYF/Desktop/UESTC/Agent/_任务"),
                "reuse_session": _to_bool(run.get("reuse_session"), True),
                "enabled": _to_bool(run.get("enabled"), True),
            },
            "access": {
                "allow_users": [str(x).strip() for x in (access.get("allow_users") or []) if str(x).strip()],
                "allow_in_group": _to_bool(access.get("allow_in_group"), False),
            },
        }
        self._mtime = mtime
        return self._cfg

    # ----- 鉴权 -----

    def _authorize(self, fields: dict[str, Any]) -> tuple[bool, str]:
        platform = str(fields.get("platform") or "qq").strip() or "qq"
        user_id = str(fields.get("user_id") or "").strip()
        group_id = str(fields.get("group_id") or "").strip()
        if group_id and not self._cfg["access"]["allow_in_group"]:
            return False, "群聊不允许调用（会写文件，风险太高）"
        if not user_id:
            return False, "拿不到调用者身份，拒绝执行"
        if not S.is_allowed(platform, user_id, self._cfg["access"]["allow_users"]):
            return False, f"{platform}:{user_id} 不在白名单里"
        return True, S.owner_key(platform, user_id)

    # ----- 执行 -----

    async def _run_dsh(self, task: str, session_id: str = "") -> tuple[str, str]:
        run = self._cfg["run"]
        key = run["api_key"]
        if not key:
            return "", "未配置 api_key（config.toml → [run] api_key）"
        dsh_exe = Path(run["dsh_exe"])
        dsh_cli = Path(run["dsh_cli"])
        if not dsh_exe.exists():
            return "", f"找不到 DeepSeek Harness 主程序：{dsh_exe}"
        # cli.js 在 app.asar 里（虚拟归档），Python 无法 stat，改查 asar 文件本身
        asar_root = Path(str(dsh_cli).split(".asar", 1)[0] + ".asar")
        if ".asar" in str(dsh_cli) and not asar_root.exists():
            return "", f"找不到 app.asar：{asar_root}"
        patch = Path(run["dsh_patch"])
        if not patch.exists():
            return "", f"找不到 provider 覆盖文件：{patch}"

        env = os.environ.copy()
        env["DSH_LLM_KEY"] = key
        env.setdefault("DEEPSEEK_API_KEY", key)  # 兜底：dsh 内部路由回退时也能拿到 key
        env.setdefault("DSH_HOME", str(Path.home() / ".dsh"))
        env["PYTHONIOENCODING"] = "utf-8"

        # 直接以 node 态起主程序，参数按列表传：绕开 cmd.exe 的引号规则（路径里有空格）
        prompt = " ".join((_TASK_PREAMBLE + task).split())
        env["ELECTRON_RUN_AS_NODE"] = "1"
        cwd = Path(run["cwd"])
        cwd.mkdir(parents=True, exist_ok=True)

        # dsh 的 --session-id 只能接已存在的会话，传个不存在的会直接报错退出，
        # 结果是任务根本没跑、却报“做完了”。所以先确认会话在磁盘上真存在。
        if session_id:
            resolved = self._session_resolve(cwd, session_id)
            if resolved:
                session_id = resolved
            else:
                logger.warning("[agent_bridge] 会话 %s 在 %s 下不存在，本次新建会话", session_id, cwd)
                session_id = ""

        # 写入范围：full_access=true（或对话里临时解锁）时给满权限。
        # headless 默认是 workspace-write，只能写 cwd 之下，桌面上建个文件都会被拒。
        try:
            import time as _time

            unlocked = _time.time() < float(getattr(self, "_unlock_until", 0.0) or 0.0)
        except Exception:  # noqa: BLE001
            unlocked = False
        full_access = bool(run.get("full_access")) or unlocked

        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]

        async def spawn(session_arg: str) -> tuple[bytes, bytes]:
            args = [
                str(dsh_exe),
                "--expose-internals",
                str(dsh_cli),
                "--profile",
                run["profile"],
                "--patch",
                str(patch),
                *(["--permission-mode", "danger-full-access"] if full_access else []),
                *(["--session-id", session_arg] if session_arg else []),
                prompt,
            ]
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(cwd),
                env=env,
                creationflags=creationflags,
            )
            try:
                return await asyncio.wait_for(proc.communicate(), timeout=run["timeout_sec"])
            except asyncio.TimeoutError:
                # 连同子进程树一起杀掉，避免 dsh/node 残留占内存
                try:
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=20,
                        creationflags=creationflags,
                    )
                except Exception:  # noqa: BLE001
                    proc.kill()
                await asyncio.sleep(0.5)
                raise

        try:
            out, err = await spawn(session_id)
        except asyncio.TimeoutError:
            return "", f"任务超过 {run['timeout_sec']} 秒被中止"

        # 桌面端开着同一个会话时，dsh 会拒绝：session "..." is already owned by an active write handle。
        # 这时换一个新会话重跑，别让整单直接失败。
        if session_id:
            low = err.decode("utf-8", "replace").lower()
            if "is already owned" in low or "does not exist" in low:
                logger.warning("[agent_bridge] 会话 %s 被占用或不存在，改用新会话重跑", session_id)
                try:
                    out, err = await spawn("")
                except asyncio.TimeoutError:
                    return "", f"任务超过 {run['timeout_sec']} 秒被中止"

        return out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    # ----- 会话复用 + 任务记忆 -----

    def _sessions_path(self) -> Path:
        path = Path(self._cfg["run"]["task_dir"]) / "sessions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _chat_sessions(self) -> dict[str, str]:
        try:
            return json.loads(self._sessions_path().read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _session_for(self, chat_id: str, *, reset: bool = False) -> str:
        """取该聊天流绑定的 dsh 会话 id。没有就返回空串，由 dsh 新建、跑完再回填。

        以前这里凭空生成一个 uuid 传 `--session-id`，但那个会话根本不存在，
        dsh 会直接拒绝：session "..." does not exist; omit --session-id to start a new Session。
        """
        data = self._chat_sessions()
        if reset:
            data.pop(chat_id, None)
            self._sessions_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return ""
        return str(data.get(chat_id) or "")

    def _session_store_dir(self, cwd: Path) -> Path:
        """dsh 按工作目录分目录存会话：--<路径里的 / \\ : 换成 ->--"""
        slug = re.sub(r"[\\/:]+", "-", str(cwd))
        return Path.home() / ".dsh" / "sessions" / f"--{slug}--"

    def _session_ids(self, cwd: Path) -> set[str]:
        """列出该工作目录下 dsh 已有的会话名。

        注意：dsh 认的会话名是**目录名**（`session-<uuid>`），不是裸 uuid。
        裸 uuid 传进去会报 does not exist，所以这里不做任何裁剪。
        """
        root = self._session_store_dir(cwd)
        if not root.is_dir():
            return set()
        return {entry.name for entry in root.iterdir()}

    def _session_resolve(self, cwd: Path, session_id: str) -> str:
        """把存的会话 id 归一成 dsh 认的目录名；找不到返回空串。"""
        ids = self._session_ids(cwd)
        if session_id in ids:
            return session_id
        if f"session-{session_id}" in ids:
            return f"session-{session_id}"
        return ""

    def _session_drop(self, chat_id: str, cwd: Path) -> str:
        """删掉该聊天流上一轮绑定的会话目录，返回被删的名字。

        会话策略：一次任务一个会话。不删的话，每换一次会话就多一个目录，
        dsh 的 session-* 会随任务次数线性堆积（实测一晚上调试留下 11 个）。
        """
        sid = self._session_for(chat_id)
        if not sid:
            return ""
        root = self._session_store_dir(cwd)
        ids = self._session_ids(cwd)
        target = sid if sid in ids else (f"session-{sid}" if f"session-{sid}" in ids else "")
        if target:
            try:
                import shutil as _shutil

                _shutil.rmtree(root / target)
                logger.info("[agent_bridge] 已删除上一轮会话 %s", target)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[agent_bridge] 删除旧会话 %s 失败（可能被占用）：%s", target, exc)
        self._session_for(chat_id, reset=True)
        return target

    def _session_save(self, chat_id: str, session_id: str) -> None:
        data = self._chat_sessions()
        data[chat_id] = session_id
        self._sessions_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _adopt_session(self, chat_id: str, cwd: Path, before: set[str]) -> str:
        """跑完回填：把这次新建出来的会话（目录名）绑给该聊天流，让下次能接上。"""
        if not chat_id:
            return ""
        root = self._session_store_dir(cwd)
        fresh = []
        for name in self._session_ids(cwd) - before:
            # 只认真写了日志的会话，空目录（跑挂的）别记下来
            if any(p.is_file() and p.stat().st_size > 0 for p in (root / name).iterdir()):
                fresh.append(name)
        if not fresh:
            return ""

        def stamp(name: str) -> float:
            try:
                return (root / name).stat().st_mtime
            except OSError:
                return 0.0

        newest = max(fresh, key=stamp)
        self._session_save(chat_id, newest)
        logger.info("[agent_bridge] 回填会话 %s → %s", chat_id[:12], newest)
        return newest

    def _task_file(self, chat_id: str) -> Path:
        safe = "".join(ch for ch in chat_id if ch.isalnum() or ch in "-_") or "default"
        path = Path(self._cfg["run"]["task_dir"]) / f"{safe}-最新.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _append_task_memory(self, chat_id: str, task: str, summary: str) -> None:
        """把本轮做了什么写进任务记忆，供下个会话开场读取。"""
        try:
            path = self._task_file(chat_id)
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
            block = f"\n## {stamp} 任务\n- 要求：{task[:200]}\n- 结果：{summary[:300]}\n"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(block)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_bridge] 写任务记忆失败：%s", exc)

    async def _progress_loop(self, started: float, limit_sec: int, chat_id: str) -> None:
        """每 45 秒报一次进度，最多 8 次；超时前 1 分钟预警。"""
        import time as _t

        try:
            for _ in range(8):
                await asyncio.sleep(45)
                elapsed = int(_t.time() - started)
                if elapsed >= limit_sec:
                    return
                left = limit_sec - elapsed
                note = f"还在干活（已 {elapsed // 60} 分 {elapsed % 60} 秒）"
                if left <= 60:
                    note = f"快到最后时限了，剩 {left} 秒，马上收尾"
                try:
                    await self.ctx.send.text(note, chat_id)
                except Exception:  # noqa: BLE001
                    return
        except asyncio.CancelledError:
            return

    @staticmethod
    def _is_sensitive(path: Path) -> bool:
        """私人档案 / 凭据 / 浏览器 Cookie 一律不外发。"""
        blocked = ("我.md", "记忆.jsonl", "_edge_profile", "id_rsa", "id_ed25519", ".env", "sessions.json")
        text = str(path).replace("\\", "/").lower()
        return any(word.lower() in text for word in blocked)

    def _write_readme(self, files: list[Path]) -> None:
        """给产物所在目录补一份 README（已存在就不覆盖）。"""
        import datetime as _dt

        dirs: dict[Path, list[Path]] = {}
        for path in files:
            dirs.setdefault(path.parent, []).append(path)
        for folder, items in dirs.items():
            readme = folder / "README.md"
            if readme.exists():
                continue
            try:
                body = (
                    f"# {folder.name}\n\n"
                    f"- 生成时间：{_dt.datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
                    f"- 产物数量：{len(items)}\n\n## 文件\n"
                    + "".join(f"- `{p.name}`（{max(1, p.stat().st_size // 1024)} KB）\n" for p in items)
                )
                readme.write_text(body, encoding="utf-8")
                logger.info("[agent_bridge] 已生成 README：%s", readme)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[agent_bridge] 写 README 失败：%s", exc)

    def _record_sent(self, chat_id: str, desc: str) -> None:
        """记录一次成功发送（最多保留最近 5 条）。"""
        import time as _t

        if not chat_id:
            return
        buf = self._sent_log.setdefault(chat_id, [])
        buf.append((_t.time(), desc))
        del buf[:-5]

    async def _auto_send(self, files: list[Path], limit: int = 3) -> str:
        """把本次新产生的文件上传并发送到当前会话（默认开启，模型不必自己 files_send）。"""
        run = self._cfg["run"]
        if run.get("auto_send_files") is False or not files:
            return ""
        try:
            self._write_readme(files)
        except Exception:  # noqa: BLE001
            pass
        max_mb = int(run.get("auto_send_max_mb", 20))
        max_bytes = max_mb * 1024 * 1024
        done: list[str] = []
        files = [p for p in files if not self._is_sensitive(p)]
        for path in files[:limit]:
            try:
                if path.stat().st_size > max_bytes:
                    done.append(f"{path.name}（超 {max_mb}MB 未发）")
                    continue
                info = await self.ctx.files.upload(path, name=path.name)
                ref = ""
                if isinstance(info, dict):
                    ref = str(info.get("file_ref") or info.get("ref") or info.get("file_key") or "")
                if not ref:
                    done.append(f"{path.name}（上传无引用）")
                    continue
                await self.ctx.files.send(ref)
                done.append(f"{path.name}（{path.stat().st_size // 1024} KB）")
                logger.info("[agent_bridge] 已发送产物：%s", path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[agent_bridge] 发送 %s 失败：%s", path, exc)
                done.append(f"{path.name}（失败）")
        result = ("已发送产物：" + "、".join(done)) if done else ""
        if done:
            chat_id = str(self._current_chat_id or "")
            self._record_sent(chat_id, "文件：" + "、".join(p.name for p in files[:limit]))
        return result

    @Tool(
        "run_pwsh",
        description=(
            "快速执行一条 PowerShell 命令（1 秒内启动，不需要起 Agent）。适合：列目录、看文件大小、压缩/解压、批量改名、"
            "统计字数、简单文本处理。禁止：删除磁盘/系统级操作/关机重启；写操作只允许在 Agent 目录内。"
        ),
        brief_description="快速跑一条 PowerShell 命令",
        parameters=[
            ToolParameterInfo(name="command", param_type=ToolParamType.STRING, description="要执行的 PowerShell 命令"),
            ToolParameterInfo(name="timeout_seconds", param_type=ToolParamType.INTEGER, description="超时秒数，默认 60"),
        ],
        timeout_ms=180000,
    )
    async def tool_run_pwsh(self, command: str = "", timeout_seconds: int = 0, **kwargs: Any) -> str:
        self._load_config()
        allowed, who = self._authorize(kwargs)
        if not allowed:
            return f"这个能力不能给你用：{who}"
        cmd = (command or "").strip()
        if not cmd:
            return "命令为空。"
        danger = ("format-volume", "clear-disk", "remove-item c:\\", "rm -rf /", "shutdown",
                  "restart-computer", "stop-computer", "remove-item -recurse c:\\windows", "rd /s /q c:\\")
        low = cmd.lower()
        if any(word in low for word in danger):
            return "这条命令被安全策略拒绝（涉及删盘/关机/系统级操作）。"
        root = str(self._cfg["run"]["cwd"]).replace("\\", "\\")
        limit = max(10, min(600, int(timeout_seconds) or 60))
        wrapped = (
            "$ProgressPreference='SilentlyContinue'; "
            f"Set-Location -LiteralPath '{root}'; "
            f"{cmd}"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", wrapped,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=root,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            return f"命令超过 {limit} 秒被中止。"
        text = (out or b"").decode("utf-8", "replace").strip()
        detail = (err or b"").decode("utf-8", "replace").strip()
        if text:
            return text[:3000]
        return "（无输出）" + (f"\nstderr: {detail[:500]}" if detail else "")

    @Tool(
        "send_file",
        description="把工作区里的文件发给用户（自动上传并发送）。参数是文件绝对路径。",
        brief_description="把文件发到聊天",
        parameters=[
            ToolParameterInfo(name="path", param_type=ToolParamType.STRING, description="文件绝对路径"),
        ],
        timeout_ms=120000,
    )
    async def tool_send_file(self, path: str = "", **kwargs: Any) -> str:
        self._load_config()
        self._current_chat_id = str(kwargs.get("stream_id") or kwargs.get("chat_id") or kwargs.get("session_id") or "")
        allowed, who = self._authorize(kwargs)
        if not allowed:
            return f"这个能力不能给你用：{who}"
        target = Path(str(path or "").strip().strip('"'))
        if not target.is_file():
            return f"文件不存在：{target}"
        if self._is_sensitive(target):
            logger.warning("[agent_bridge] 拒绝外发敏感文件：%s", target)
            return "这个文件属于私人档案/凭据，我不会发出去。"
        return (await self._auto_send([target])) or "没发出去。"

    @Tool(
        "run_agent_task",
        description=(
            "把一件**需要动手做**的复杂任务交给编程 Agent（dsh）执行：写代码并运行、批量处理文件、"
            "生成脚本/数据、多步调试、处理 office 文件等。普通问答、查资料、单个文档生成不要用它。"
            "它会真的读写 Agent 目录下的文件，耗时通常 20~120 秒，结果是一段简短汇报。"
            "触发信号：用户说「干活」「交给 agent」「用 agent 做」「帮我写个脚本并跑一下」"
            "「批量处理这些文件」「把这堆文件转成 xx」时优先用它。"
        ),
        brief_description="让编程 Agent 实际动手做复杂任务（慢）",
        timeout_ms=1800000,
        parameters=[
            ToolParameterInfo(
                name="task",
                param_type=ToolParamType.STRING,
                description="要说清楚的任务描述，含目标、输入在哪、期望产物；越具体越好",
            ),
            ToolParameterInfo(
                name="timeout_seconds",
                param_type=ToolParamType.INTEGER,
                description="本次任务最长允许秒数（最多 1800）；留空时从任务文字里解析「最多N分钟」",
            ),
        ],
    )
    async def tool_run_agent_task(self, task: str = "", timeout_seconds: int = 0, **kwargs: Any) -> str:
        self._load_config()
        if not self._cfg["run"]["enabled"]:
            return "Agent 桥接已关闭。"
        allowed, who = self._authorize(kwargs)
        logger.info("[agent_bridge] 调用：%s 允许=%s 任务=%r", who, allowed, task[:60])
        if not allowed:
            return f"这个能力不能给你用：{who}"

        task = task.strip()
        if not task:
            return "任务描述是空的。"
        # 用户可自定超时：参数优先，其次从文字里解析，最后用默认值
        limit_sec = int(timeout_seconds) if timeout_seconds else _parse_duration(task, self._cfg["run"]["timeout_sec"])
        limit_sec = max(30, min(1800, limit_sec))
        self._cfg["run"]["timeout_sec"] = limit_sec
        logger.info("[agent_bridge] 本次超时上限 %ss", limit_sec)

        import time as _t

        # 权限：配置里 full_access=true 时长期有效；对话里可临时收回/再开
        is_private = not str(kwargs.get("group_id") or "").strip()
        cfg_full = bool(self._cfg["run"].get("full_access"))
        if "启用完全权限" in task:
            if not is_private:
                return "完全权限只能在私聊里启用（群里说这句无效）。"
            self._unlock_until = float("inf")
            logger.warning("[agent_bridge] 完全权限已开启（by %s）", who)
            return "完全权限已开启：我可以读写整台机器、执行任意命令。说「收回完全权限」可关闭。"
        if "收回完全权限" in task:
            self._unlock_until = 0.0
            return "已收回完全权限（本进程内有效）。要彻底关闭请把 config.toml 里 full_access 改成 false。"
        if "换个新对话" in task or "重置会话" in task:
            chat_key = str(kwargs.get("stream_id") or kwargs.get("chat_id") or kwargs.get("session_id") or "default")
            self._session_for(chat_key, reset=True)
            return "好，已经开了一个新对话，之前的上下文不再带过来（任务记忆文件还在，需要的话我可以去读）。"

        chat_id = str(kwargs.get("stream_id") or kwargs.get("chat_id") or kwargs.get("session_id") or "")

        # 队列式派单：秒回收执，后台执行完再推送（默认开启）
        if self._cfg["run"].get("queue_enabled", True) and not any(
            w in task for w in ("立刻做", "马上做", "同步执行")
        ):
            try:
                record = self._enqueue(task, chat_id, who, limit_sec)
                self._ensure_worker()
                return (
                    f"收到，已排单 {record['id']}（队列里还有 {record.get('pending', 1)} 个）。"
                    f"最多 {limit_sec // 60} 分钟，做完我把结果和文件直接发你。"
                    "想看进度可以问我「队列情况」。"
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[agent_bridge] 排单失败，改为同步执行：%s", exc)
        unlocked = _t.time() < self._unlock_until
        try:
            if chat_id:
                await self.ctx.send.text(
                    f"开始干活了，最多 {limit_sec // 60} 分钟" + ("（完全权限已开启）" if unlocked else ""),
                    chat_id,
                )
        except Exception:  # noqa: BLE001
            pass
        started = _t.time()
        progress = asyncio.create_task(self._progress_loop(started, limit_sec, chat_id)) if chat_id else None
        # 会话策略：reuse_session=true 才接上上一轮；否则先删旧会话再开新的
        dsh_session = ""
        if chat_id:
            if self._cfg["run"].get("reuse_session", True):
                dsh_session = self._session_for(chat_id)
            else:
                self._session_drop(chat_id, Path(self._cfg["run"]["cwd"]))
        # 任务记忆：让新会话先读它，等效“有记忆但不背历史包袱”
        memo = self._task_file(chat_id) if chat_id else None
        if memo and memo.exists():
            task = f"（开头请先读 {memo} 了解之前做过什么，再开始）\n" + task
        cwd = Path(self._cfg["run"]["cwd"])
        before = _snapshot(cwd)
        before_ids = self._session_ids(cwd)
        try:
            out, err = await self._run_dsh(task, dsh_session)
        finally:
            if progress is not None:
                progress.cancel()
        self._adopt_session(chat_id, cwd, before_ids)
        after = _snapshot(cwd)
        limit = self._cfg["run"]["max_output_chars"]
        _auto = _diff_snapshot(before, after)
        if chat_id:
            self._append_task_memory(
                chat_id, task, out.strip()[:300] if out.strip() else (err or "")[:300] or "无输出"
            )
        # 自动发送本次新生成/改动的产物（模型不需要自己去 files_send）
        sent_note = ""
        try:
            sent_note = await self._auto_send(_auto)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_bridge] 自动发送失败：%s", exc)
            sent_note = f"（产物已生成但发送失败：{exc}）"

        if out.strip():
            text = out.strip()
            if len(text) > limit:
                text = text[:limit] + "…（输出过长已截断）"
            return (sent_note + "\n" + text) if sent_note else text
        detail = (err or "").strip()
        logger.warning("[agent_bridge] 无输出，stderr：%s", detail[:400])
        if "MISSING_CREDENTIAL" in detail:
            return "模型凭证没配好（MISSING_CREDENTIAL），检查 config.toml 的 api_key。"
        return "任务没产出结果。stderr：" + (detail[:limit] or "（空）")


    # ================= 队列式派单 =================

    def _queue_dir(self) -> Path:
        path = Path(self._cfg["run"]["task_dir"]) / "inbox"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _outbox_dir(self) -> Path:
        path = Path(self._cfg["run"]["task_dir"]) / "outbox"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _enqueue(self, task: str, chat_id: str, by: str, limit_sec: int) -> dict:
        """下单：写一个任务文件，立刻返回回执。"""
        import time as _t

        seq = int(_t.time() * 1000) % 1000000
        record = {
            "id": f"t{seq}",
            "task": task,
            "chat_id": chat_id,
            "by": by,
            "limit_sec": limit_sec,
            "status": "pending",
            "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        path = self._queue_dir() / f"{record['id']}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("[agent_bridge] 已排单 %s（by %s，%ss）", record["id"], by, limit_sec)
        pending = len(list(self._queue_dir().glob("*.json")))
        record["pending"] = pending
        return record

    def _ensure_worker(self) -> None:
        if getattr(self, "_worker", None) is None or self._worker.done():
            self._worker = asyncio.create_task(self._worker_loop())
            logger.info("[agent_bridge] 后台工人已启动")

    async def _worker_loop(self) -> None:
        """每 8 秒扫一次收件箱，按顺序执行任务并把产物发回下单的会话。"""
        import time as _t

        while True:
            try:
                await asyncio.sleep(8)
                files = sorted(self._queue_dir().glob("*.json"))
                for path in files:
                    try:
                        record = json.loads(path.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001
                        continue
                    if record.get("status") != "pending":
                        continue
                    record["status"] = "running"
                    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                    await self._run_queued(record, path)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("[agent_bridge] 工人循环异常：%s", exc)
                await asyncio.sleep(5)

    async def _run_queued(self, record: dict, path: Path) -> None:
        import time as _t

        chat_id = str(record.get("chat_id") or "")
        task = str(record.get("task") or "")
        limit_sec = int(record.get("limit_sec") or self._cfg["run"]["timeout_sec"])
        self._cfg["run"]["timeout_sec"] = limit_sec
        started = _t.time()
        cwd = Path(self._cfg["run"]["cwd"])
        before = _snapshot(cwd)
        dsh_session = ""
        if chat_id:
            if self._cfg["run"].get("reuse_session", True):
                dsh_session = self._session_for(chat_id)
            else:
                self._session_drop(chat_id, cwd)
        memo = self._task_file(chat_id) if chat_id else None
        if memo and memo.exists():
            task = f"（开头请先读 {memo} 了解之前做过什么，再开始）\n" + task

        note = f"单 {record['id']} 开始跑了，最多 {limit_sec // 60} 分钟，做完我直接发你。"
        try:
            if chat_id:
                await self.ctx.send.text(note, chat_id)
        except Exception:  # noqa: BLE001
            pass

        before_ids = self._session_ids(cwd)
        status, summary = "done", ""
        try:
            out, err = await asyncio.wait_for(self._run_dsh(task, dsh_session), timeout=limit_sec + 60)
            out_text = (out or "").strip()
            err_text = (err or "").strip()
            if out_text:
                summary = out_text[:600]
            else:
                # 没有 stdout 就是没干成事，别把 stderr 当成果报成“做完了”
                status = "failed"
                summary = err_text[:600] or "dsh 没有输出任何结果"
        except asyncio.TimeoutError:
            status = "timeout"
            summary = f"超过 {limit_sec} 秒未完成，已中止。"
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            summary = f"执行出错：{exc}"
        self._adopt_session(chat_id, cwd, before_ids)

        after = _snapshot(cwd)
        changed = _diff_snapshot(before, after)
        sent = ""
        try:
            sent = await self._auto_send(changed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_bridge] 派单产物发送失败：%s", exc)

        record.update(
            {
                "status": status,
                "finished": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_sec": int(_t.time() - started),
                "summary": summary,
                "files": [str(p) for p in changed[:10]],
            }
        )
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        (self._outbox_dir() / f"{record['id']}.md").write_text(
            f"# 单 {record['id']}（{status}）\n\n- 任务：{record.get('task', '')[:300]}\n"
            f"- 耗时：{record.get('elapsed_sec')}s\n- 产物：\n"
            + "".join(f"  - {p}\n" for p in changed[:10])
            + f"\n## 结果\n{summary}\n",
            encoding="utf-8",
        )
        if chat_id:
            self._append_task_memory(chat_id, record.get("task", ""), summary)
            head = {"done": "做完了", "timeout": "超时了", "failed": "出错了"}.get(status, "结束了")
            tail = f"\n{sent}" if sent else ""
            brief = " ".join(summary.split())
            if brief:
                tail += f"\n{brief[:300]}{'…' if len(brief) > 300 else ''}"
            try:
                await self.ctx.send.text(f"单 {record['id']} {head}，用时 {record.get('elapsed_sec')} 秒。{tail}", chat_id)
            except Exception:  # noqa: BLE001
                pass

    @Tool(
        "agent_queue_status",
        description="查看派单队列：正在跑什么、排队几个、最近完成了什么。",
        brief_description="查看派单队列",
        parameters=[],
        timeout_ms=15000,
    )
    async def tool_queue_status(self, **kwargs: Any) -> str:
        self._load_config()
        allowed, who = self._authorize(kwargs)
        if not allowed:
            return f"这个能力不能给你用：{who}"
        rows = []
        for path in sorted(self._queue_dir().glob("*.json")):
            try:
                r = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            rows.append(f"- {r.get('id')} [{r.get('status')}] {(r.get('task') or '')[:40]}")
        return "\n".join(rows[-12:]) if rows else "队列是空的。"


    @HookHandler(
        "maisaka.planner.before_request",
        name="sent_echo_guard",
        description="提醒 planner：历史里出现的是机器人自己发出的，不是用户上传",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        timeout_ms=3000,
        error_policy=ErrorPolicy.SKIP,
    )
    async def on_sent_echo_guard(self, session_id: str = "", items: Any = None, **kwargs: Any) -> dict[str, Any] | None:
        try:
            import time as _t

            if not isinstance(items, list) or not items:
                return None
            buf = self._sent_log.get(str(session_id or "")) or []
            recent = [d for ts, d in buf if _t.time() - ts <= 300]
            if not recent:
                return None
            note = (
                "【事实提醒】以下内容是**你自己**通过工具发给用户的，不是用户上传给你的："
                + "；".join(recent[-3:])
                + "。历史里若出现这些文件名或内容，那是你的发送动作回显；"
                "不要否认发过、不要说自己无法访问本地文件或无法发送文件。"
            )
            out_items = list(items)
            out_items.append(
                {
                    "item_type": "SystemMessageItem",
                    "meta": {
                        "item_id": "sent-" + str(int(_t.time() * 1000)),
                        "logical_turn_id": None,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    },
                    "parts": [{"type": "text", "text": note}],
                }
            )
            out = dict(kwargs)
            out["session_id"] = session_id
            out["items"] = out_items
            logger.info("[agent_bridge] 已注入发送事实提醒：%s", note[:60])
            return {"action": "continue", "modified_kwargs": out}
        except Exception as exc:  # noqa: BLE001
            logger.warning("[agent_bridge] 发送事实提醒失败：%s", exc)
            return None


def create_plugin() -> AgentBridgePlugin:
    """Runner 入口。"""
    return AgentBridgePlugin()
