"""
jquants_key.py — J-Quants APIキーの読み込み（キーはコードに書かない）

優先順:
  1. 環境変数 JQUANTS_API_KEY
  2. jquants_config.py の JQUANTS_API_KEY（git対象外。jquants_config.example.py をコピーして作成）

使い方:
  from jquants_key import get_jquants_api_key
  key = get_jquants_api_key()               # 見つからなければ None
  key = get_jquants_api_key(required=True)  # 見つからなければ RuntimeError

サブフォルダ（stock_ml/, validation/）からは、リポジトリ直下を sys.path に加えてから import する。
"""
import importlib.util
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "jquants_config.py"
PLACEHOLDER = "your_api_key_here"


def get_jquants_api_key(required=False):
    key = os.environ.get("JQUANTS_API_KEY", "").strip()
    if not key and CONFIG_FILE.exists():
        spec = importlib.util.spec_from_file_location("jquants_config", CONFIG_FILE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        key = str(getattr(mod, "JQUANTS_API_KEY", "")).strip()
    if key == PLACEHOLDER:
        key = ""
    if not key and required:
        raise RuntimeError(
            "J-Quants APIキーが見つかりません。jquants_config.example.py を jquants_config.py に"
            "コピーしてキーを記入するか、環境変数 JQUANTS_API_KEY を設定してください。")
    return key or None
