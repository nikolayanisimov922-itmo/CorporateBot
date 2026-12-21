"""Разовая авторизация Google для бота встреч (под почтой bot@).

Запускать НА MAC MINI, в окне Терминала через экран (VNC), а не по ssh — нужен браузер:
    cd ~/CorporateBot
    .venv/bin/pip install google-auth-oauthlib
    .venv/bin/python -m meetbot.tools.google_auth

Откроется браузер: войти под bot@, разрешить «Календарь — просмотр» и «Диск — файлы,
созданные приложением». Появится meetbot/google_token.json (в git не попадает).
Ключ клиента берётся тот же, что у сценариев: content_kb/tools/client_secret.json.
Старый токен сценариев (content_kb/tools/token.json) не трогается.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLIENT_SECRET = ROOT / "content_kb" / "tools" / "client_secret.json"
TOKEN = ROOT / "meetbot" / "google_token.json"


def main() -> int:
    from google_auth_oauthlib.flow import InstalledAppFlow

    from meetbot.google_api import SCOPES

    secret = Path(sys.argv[1]) if len(sys.argv) > 1 else CLIENT_SECRET
    if not secret.is_file():
        print(f"Нет файла {secret}. Нужен client_secret.json OAuth-клиента bot@ (тот же, что для сценариев).")
        return 1
    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    print("Сейчас откроется браузер. Войдите под почтой бота bot@ и разрешите доступ.")
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    TOKEN.write_text(creds.to_json(), encoding="utf-8")
    print(f"Готово: {TOKEN}")
    print("Теперь перезапустите бота встреч: pm2 restart meetbot — и напишите ему /google_check.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
