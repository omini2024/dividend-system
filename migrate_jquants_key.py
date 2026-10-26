#!/usr/bin/env python3
"""
migrate_jquants_key.py — annual_select.py に直書きされたAPIキーを jquants_config.py へ移す（1回だけ実行）

  cd ~/dividend-system && .venv/bin/python migrate_jquants_key.py

- 手元の annual_select.py（キーを書き込んだ状態）からキーを読み取り、jquants_config.py を作成（権限600）
- 既に jquants_config.py がある場合は上書きしない
- 実行後、annual_select.py は git の最新版（キーなし）に戻してよい
"""
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
src = ROOT / "annual_select.py"
dst = ROOT / "jquants_config.py"

if dst.exists():
    sys.exit(f"{dst.name} は既にあります。内容を確認してください（上書きしません）。")
m = re.search(r'^JQUANTS_API_KEY\s*=\s*["\']([^"\']+)["\']', src.read_text(encoding="utf-8"), re.M)
if not m or m.group(1) in ("", "your_api_key_here"):
    sys.exit("annual_select.py に有効なキーが見つかりません。jquants_config.example.py をコピーして手で記入してください。")
key = m.group(1)
dst.write_text(
    "# J-Quants APIキー（git対象外・コミット禁止）\n"
    f'JQUANTS_API_KEY = "{key}"\n', encoding="utf-8")
os.chmod(dst, 0o600)
print(f"{dst.name} を作成しました（キー: {key[:4]}…{key[-4:]}, 権限600）")
