"""Google под служебной почтой bot@ (ТЗ, раздел 3.3): Календарь (чтение) и Google Docs.

Ключ — meetbot/google_token.json (не в git), получается один раз скриптом
meetbot/tools/google_auth.py. Старый токен сценариев (content_kb/tools/token.json) не трогаем.

Документ создаётся через Drive (текст → Google Doc), поэтому хватает прав drive.file.
Доступ к документу: сначала «все в домене ivanogienko.work» (читатель); если Google
не разрешает (bot@ вне домена), — читателями добавляются почты руководителей-участников.
Google API синхронный — вызываем в отдельном потоке, с повторами 5/15/30 с.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import pathlib
import re

from meetbot.retry import ApiError, with_retries

SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/calendar.readonly",
]
DOC_MIME = "application/vnd.google-apps.document"
FOLDER_MIME = "application/vnd.google-apps.folder"
OWN_FOLDER_NAME = "Транскрипты встреч руководителей (бот встреч)"

log = logging.getLogger(__name__)


class GoogleNotConfigured(Exception):
    pass


def _http_error(err) -> ApiError:
    status = getattr(getattr(err, "resp", None), "status", 0) or 0
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 0
    text = str(err)
    # «API не включён» — Google даёт ссылку на включение: сохраняем её целиком.
    m = re.search(r"https://console\.(?:developers|cloud)\.google\.com/\S+?(?=[\s\"'<>]|$)", text)
    hint = f" Включить: {m.group(0).rstrip('.,')}" if m else ""
    return ApiError("google", status, text[:250] + hint)


class Google:
    def __init__(self, token_path: str, domain: str = "ivanogienko.work") -> None:
        self.token_path = token_path
        self.domain = domain
        self._creds = None
        self._cal = None
        self._drive = None

    @property
    def configured(self) -> bool:
        return pathlib.Path(self.token_path).is_file()

    # --- подключение -----------------------------------------------------------------------
    def _services(self):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        if not self.configured:
            raise GoogleNotConfigured(f"нет файла {self.token_path}")
        if self._creds is None:
            self._creds = Credentials.from_authorized_user_file(self.token_path, SCOPES)
        if not self._creds.valid:
            if self._creds.expired and self._creds.refresh_token:
                self._creds.refresh(Request())
                pathlib.Path(self.token_path).write_text(self._creds.to_json(), encoding="utf-8")
                self._cal = self._drive = None
            else:
                raise GoogleNotConfigured("ключ Google недействителен — нужно заново авторизоваться")
        if self._cal is None:
            self._cal = build("calendar", "v3", credentials=self._creds, cache_discovery=False)
            self._drive = build("drive", "v3", credentials=self._creds, cache_discovery=False)
        return self._cal, self._drive

    async def _run(self, fn, what: str):
        from googleapiclient.errors import HttpError

        def call():
            try:
                return fn(*self._services())
            except HttpError as err:
                raise _http_error(err) from err
            except (OSError, TimeoutError) as err:
                raise ApiError("google", 0, f"сеть: {err}") from err

        return await with_retries(lambda: asyncio.to_thread(call), f"google {what}")

    # --- Календарь ---------------------------------------------------------------------------
    async def events(self, start: dt.datetime, end: dt.datetime) -> list[dict]:
        def fn(cal, _drive):
            out, token = [], None
            while True:
                res = cal.events().list(
                    calendarId="primary", timeMin=start.isoformat(), timeMax=end.isoformat(),
                    singleEvents=True, orderBy="startTime", maxResults=250, pageToken=token,
                ).execute()
                out.extend(res.get("items", []))
                token = res.get("nextPageToken")
                if not token:
                    return out

        return await self._run(fn, "calendar.events")

    async def find_event(self, conference_id: str, around: dt.datetime | None) -> dict | None:
        """Событие календаря бота с тем же кодом Google Meet (± сутки от начала встречи)."""
        if not conference_id or around is None:
            return None
        evs = await self.events(around - dt.timedelta(days=1), around + dt.timedelta(days=1))
        code = conference_id.lower()
        for ev in evs:
            if event_conference_id(ev).lower() == code:
                return ev
        return None

    # --- Документы ---------------------------------------------------------------------------
    async def create_doc(self, title: str, text: str, folder_id: str, share_emails: list[str]) -> tuple[str, str]:
        """Создаёт Google Doc с текстом. Возвращает (ссылка, папка, в которую положили)."""
        from googleapiclient.http import MediaInMemoryUpload

        def make(drive, parent):
            body = {"name": title, "mimeType": DOC_MIME}
            if parent:
                body["parents"] = [parent]
            media = MediaInMemoryUpload(text.encode("utf-8"), mimetype="text/plain", resumable=False)
            return drive.files().create(body=body, media_body=media, fields="id,webViewLink",
                                        supportsAllDrives=True).execute()

        def fn(_cal, drive):
            used = folder_id
            try:
                f = make(drive, folder_id)
            except Exception as err:  # noqa: BLE001 — нет доступа к папке из .env
                status = getattr(getattr(err, "resp", None), "status", 0)
                if folder_id and str(status) in ("403", "404"):
                    log.warning("Папка %s недоступна (%s) — кладу в свою папку бота", folder_id, status)
                    used = own_folder(drive)
                    f = make(drive, used)
                else:
                    raise
            share(drive, f["id"], self.domain, share_emails)
            return f.get("webViewLink") or f"https://docs.google.com/document/d/{f['id']}/edit", used

        return await self._run(fn, "docs.create")

    async def check(self, folder_id: str) -> list[str]:
        """Для /google_check: что работает. Создаёт и удаляет пробный документ."""
        lines = []
        now = dt.datetime.now(dt.timezone.utc)
        evs = await self.events(now, now + dt.timedelta(days=7))
        lines.append(f"✅ Календарь: событий на 7 дней — {len(evs)}")
        url, used = await self.create_doc("Проверка бота встреч — можно удалить", "Проверка.", folder_id, [])
        lines.append("✅ Документ создан" + (" в папке из .env" if used == folder_id else
                                              f" в своей папке бота (папка из .env недоступна)"))

        def cleanup(_cal, drive):
            doc_id = url.split("/d/")[1].split("/")[0] if "/d/" in url else ""
            if doc_id:
                drive.files().delete(fileId=doc_id, supportsAllDrives=True).execute()

        await self._run(cleanup, "docs.delete")
        return lines


def event_conference_id(ev: dict) -> str:
    cid = ((ev.get("conferenceData") or {}).get("conferenceId") or "")
    if not cid:
        link = ev.get("hangoutLink") or ""
        cid = link.rstrip("/").rsplit("/", 1)[-1] if "meet.google.com" in link else ""
    return cid


def event_start(ev: dict) -> dt.datetime | None:
    s = (ev.get("start") or {}).get("dateTime")
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def event_emails(ev: dict) -> list[tuple[str, str]]:
    out = []
    for a in ev.get("attendees") or []:
        email = (a.get("email") or "").lower()
        if email and not a.get("resource"):
            out.append((email, a.get("displayName") or ""))
    org = (ev.get("organizer") or {}).get("email")
    if org and org.lower() not in {e for e, _ in out}:
        out.append((org.lower(), (ev.get("organizer") or {}).get("displayName") or ""))
    return out


def own_folder(drive) -> str:
    res = drive.files().list(q=f"mimeType='{FOLDER_MIME}' and name='{OWN_FOLDER_NAME}' and trashed=false",
                             fields="files(id)", pageSize=5).execute()
    if res.get("files"):
        return res["files"][0]["id"]
    return drive.files().create(body={"name": OWN_FOLDER_NAME, "mimeType": FOLDER_MIME}, fields="id").execute()["id"]


def share(drive, file_id: str, domain: str, emails: list[str]) -> None:
    try:
        drive.permissions().create(fileId=file_id, body={"type": "domain", "role": "reader", "domain": domain},
                                   sendNotificationEmail=False, supportsAllDrives=True).execute()
        return
    except Exception as err:  # noqa: BLE001
        log.info("Доступ по домену не выдан (%s) — даю доступ участникам по почте", str(err)[:150])
    for email in emails:
        try:
            drive.permissions().create(fileId=file_id, body={"type": "user", "role": "reader", "emailAddress": email},
                                       sendNotificationEmail=False, supportsAllDrives=True).execute()
        except Exception:  # noqa: BLE001
            log.warning("Не удалось дать доступ к документу %s для %s", file_id, email)
