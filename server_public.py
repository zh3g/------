from backend import config, security
from run_local import load_model_key
from backend.app import create_app
from waitress import serve
config.ensure_dirs()
load_model_key()
security.admin_token()
serve(create_app(), host="0.0.0.0", port=8872, threads=8)