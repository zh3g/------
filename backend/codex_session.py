"""Use an explicitly configured, signed-in Codex CLI for image/structure reading."""
import base64
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import config


def _has_reparse_point(directory):
    directory = Path(directory).absolute()
    for path in (directory, *directory.parents):
        if os.path.islink(path):
            return True
        if os.name == "nt" and os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    return False


def _temp_base():
    try:
        base = Path(tempfile.gettempdir()).resolve()
        if not _has_reparse_point(base):
            # Windows ACLs can deny file creation even when os.access reports writable.
            with tempfile.TemporaryFile(dir=base):
                pass
            return base
    except (OSError, RuntimeError):
        pass
    base = (config.DATA_DIR / "codex-tmp").resolve()
    base.mkdir(parents=True, exist_ok=True)
    if _has_reparse_point(base):
        raise OSError("Codex 备用临时目录含有重解析点")
    return base


def complete(messages, timeout):
    base_dir = _temp_base()
    env = os.environ.copy()
    env.update({name: str(base_dir) for name in ("TEMP", "TMP", "TMPDIR")})
    with tempfile.TemporaryDirectory(prefix="chart-model-", dir=str(base_dir)) as tmp:
        root = Path(tmp)
        answer = root / "response.json"
        args = [os.environ["CHARTAUDIT_CODEX_CLI"], "-a", "never", "exec", "--ephemeral",
                "--ignore-user-config", "--skip-git-repo-check", "--sandbox", "read-only",
                "-c", 'web_search="disabled"', "-o", str(answer)]
        for feature in ("apps", "plugins", "shell_tool", "unified_exec", "multi_agent",
                        "browser_use", "computer_use"):
            args.extend(["--disable", feature])
        prompt = ["Read only the supplied image or structural preview. Use no tools. Return pure JSON."]
        for message in messages:
            content = message["content"]
            if isinstance(content, str):
                prompt.append(content)
                continue
            for index, part in enumerate(content):
                if part.get("type") == "text":
                    prompt.append(part["text"])
                elif part.get("type") == "image_url":
                    data = part["image_url"]["url"].split(",", 1)[1]
                    image = root / f"image-{index}.png"
                    image.write_bytes(base64.b64decode(data, validate=True))
                    args.extend(["-i", str(image)])
        try:
            result = subprocess.run([*args, "-"], input="\n\n".join(prompt).encode("utf-8"),
                                    cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=timeout, check=False)
            if result.returncode == 0 and answer.is_file():
                return {"ok": True, "content": answer.read_text("utf-8"), "finish_reason": "stop",
                        "model": "Codex"}
        except (OSError, subprocess.TimeoutExpired):
            pass
        return {"ok": False, "error": "本地 Codex 会话未完成模型读取", "model": "Codex"}
