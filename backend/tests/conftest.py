"""Keep API tests and their cached credentials independent of the local server."""
import pytest

from backend import config, security


@pytest.fixture(scope="session", autouse=True)
def isolated_runtime(tmp_path_factory):
    root = tmp_path_factory.mktemp("chartaudit-runtime")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "DATA_DIR", root)
        patch.setattr(config, "DB_PATH", root / "chartaudit.sqlite3")
        patch.setattr(config, "AUDITS_DIR", root / "audits")
        patch.setattr(config, "MASTER_KEY_PATH", root / "master.key")
        patch.setattr(config, "ADMIN_TOKEN_PATH", root / "admin-token")
        for name in ("_MASTER", "_FERNET", "_ADMIN_CACHE"):
            patch.setattr(security, name, None)
        patch.delenv("CHARTAUDIT_AI_KEY", raising=False)
        yield
