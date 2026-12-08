from pathlib import Path
from subprocess import CompletedProcess

from backend import codex_session


def test_reparse_temp_uses_safe_output_and_environment(tmp_path, monkeypatch):
    unsafe = tmp_path / "acp-temp"
    unsafe.mkdir()
    base = tmp_path / "data" / "codex-tmp"
    monkeypatch.setattr(codex_session.config, "DATA_DIR", base.parent)
    monkeypatch.setattr(codex_session.tempfile, "gettempdir", lambda: str(unsafe))
    monkeypatch.setattr(codex_session, "_has_reparse_point", lambda path: path == unsafe)
    monkeypatch.setenv("CHARTAUDIT_CODEX_CLI", "codex")
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(unsafe))

    def run(args, *, cwd, env, **kwargs):
        assert cwd.is_dir() and cwd.parent == base and cwd.name.startswith("chart-model-")
        output = Path(args[args.index("-o") + 1])
        assert output == cwd / "response.json"
        assert all(env[name] == str(base) for name in ("TEMP", "TMP", "TMPDIR"))
        output.write_text('{"ok": true}', encoding="utf-8")
        return CompletedProcess(args, 0)

    monkeypatch.setattr(codex_session.subprocess, "run", run)
    assert codex_session.complete([], timeout=1)["content"] == '{"ok": true}'
    assert list(base.iterdir()) == []
