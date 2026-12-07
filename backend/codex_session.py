"""Use an explicitly configured, signed-in Codex CLI for image/structure reading."""
import base64
import os
from pathlib import Path
import subprocess
import tempfile


def complete(messages, timeout):
    with tempfile.TemporaryDirectory(prefix="chart-model-") as tmp:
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
                                    cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=timeout, check=False)
            if result.returncode == 0 and answer.is_file():
                return {"ok": True, "content": answer.read_text("utf-8"), "finish_reason": "stop",
                        "model": "Codex"}
        except (OSError, subprocess.TimeoutExpired):
            pass
        return {"ok": False, "error": "本地 Codex 会话未完成模型读取", "model": "Codex"}
