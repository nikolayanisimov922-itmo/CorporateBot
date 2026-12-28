"""«🎬 Сценарий ролика»: Google Диск (только чтение, под bot@) и обработка файлов.

Ключи bot@: content_kb/tools/client_secret.json и token.json (не в git, лежат на
Mac mini). Карта папок — content_kb/drive_map.md. Папки 01 Personal data, Checks,
Estimates, Source files НЕ читаем никогда.

Все функции блокирующие — вызывать через asyncio.to_thread.
Нужно на Mac mini: brew install poppler ffmpeg; pip install google-api-python-client pillow pillow-heif.
"""
from __future__ import annotations

import io
import logging
import os
import pathlib
import re
import shutil
import subprocess
from dataclasses import dataclass, field

FOLDER = "application/vnd.google-apps.folder"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.file"]
FORBIDDEN = ("personal data", "checks", "estimates", "source files")
IMG_EXT = {"jpg", "jpeg", "png", "heic", "heif", "webp"}
VIDEO_EXT = {"mp4", "mov", "m4v"}
MAX_PX = 1568  # больше Claude всё равно не смотрит
MAX_RENDERS, PHOTOS_PER_FOLDER, MAX_PHOTOS, MAX_VIDEOS, MAX_ALBUM_PAGES = 20, 4, 16, 2, 6
MAX_VIDEO_BYTES = 400 * 1024 * 1024
WORK = pathlib.Path("data") / "content" / "tmp"


class DriveError(Exception):
    pass


def file_link(fid: str) -> str:
    return f"https://drive.google.com/file/d/{fid}/view"


def folder_link(fid: str) -> str:
    return f"https://drive.google.com/drive/folders/{fid}"


def credentials(token_path: str):
    """Ключ bot@ (OAuth). token.json обновляется сам (refresh token)."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not os.path.exists(token_path):
        raise DriveError(f"нет файла {token_path} — перенесите token.json бота bot@ на Mac mini")
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            pathlib.Path(token_path).write_text(creds.to_json(), encoding="utf-8")
        else:
            raise DriveError("ключ bot@ недействителен — нужно заново войти (drive_bot_test.py)")
    return creds


def service(token_path: str):
    """Drive API под bot@."""
    from googleapiclient.discovery import build

    return build("drive", "v3", credentials=credentials(token_path), cache_discovery=False)


def _forbidden(name: str) -> bool:
    n = name.casefold()
    return any(f in n for f in FORBIDDEN)


def children(svc, parent_id: str) -> list[dict]:
    out, page = [], None
    while True:
        res = svc.files().list(
            q=f"'{parent_id}' in parents and trashed=false",
            includeItemsFromAllDrives=True, supportsAllDrives=True,
            fields="nextPageToken, files(id,name,mimeType,size,modifiedTime)",
            orderBy="name", pageSize=500, pageToken=page,
        ).execute()
        out += [f for f in res.get("files", []) if not _forbidden(f["name"])]
        page = res.get("nextPageToken")
        if not page:
            return out


def child(svc, parent: dict | None, contains: str) -> dict | None:
    if not parent:
        return None
    return next((f for f in children(svc, parent["id"]) if f["mimeType"] == FOLDER
                 and contains.casefold() in f["name"].casefold()), None)


def find_project_root(svc, number: str) -> dict | None:
    """Корневая папка «NNN · адрес» (для США «USNNN · …»), а не вложенная «NNN-02 Design».

    Отличаем по символу сразу после номера: у корня — пробел или «·», у вложенной — «-0N».
    Слово «Design» в названии корня бывает (343 · … Dubai Design Resource Centre), его не смотрим.
    """
    number = number.strip().upper()
    q = f"mimeType='{FOLDER}' and name contains '{number}' and trashed=false"
    pattern = re.compile(rf"^{re.escape(number)}(\s|·|$)", re.IGNORECASE)
    page = None
    while True:
        res = svc.files().list(q=q, corpora="allDrives", includeItemsFromAllDrives=True, supportsAllDrives=True,
                               fields="nextPageToken, files(id,name,modifiedTime)", pageSize=100,
                               pageToken=page).execute()
        for f in res.get("files", []):
            if pattern.match(f["name"].strip()):
                return f
        page = res.get("nextPageToken")
        if not page:
            return None


ROOT_RE = re.compile(r"^((?:US)?\d{2,4})(?:\s|·|$)", re.IGNORECASE)
STOP = {"the", "and", "villa", "unit", "apt", "apartment", "dubai", "tower", "проект", "project", "ролик"}


def normalize_number(raw) -> str | None:
    """«343», «343-02», «проект 343», «US 112», «us112-02» → «343» / «US112». Иначе None."""
    m = re.search(r"(US)?\s*(\d{2,4})", str(raw or ""), re.IGNORECASE)
    if not m:
        return None
    return ("US" if m.group(1) else "") + m.group(2)


def root_number(root: dict) -> str:
    m = ROOT_RE.match(root["name"].strip())
    return m.group(1).upper() if m else root["id"]


def _search_folders(svc, word: str) -> list[dict]:
    word = word.replace("'", "\\'")
    q = f"mimeType='{FOLDER}' and name contains '{word}' and trashed=false"
    out, page = [], None
    while True:
        res = svc.files().list(q=q, corpora="allDrives", includeItemsFromAllDrives=True, supportsAllDrives=True,
                               fields="nextPageToken, files(id,name,modifiedTime)", pageSize=100,
                               pageToken=page).execute()
        out += res.get("files", [])
        page = res.get("nextPageToken")
        if not page or len(out) > 400:
            return out


def find_projects(svc, number: str | None = None, hint: str | None = None) -> list[dict]:
    """Корневые папки проектов по номеру ИЛИ по куску названия («Lakeside Cafe», «Valencia»).

    По номеру — ровно одна папка «NNN · …». По названию — все корневые папки, где есть
    все значимые слова подсказки (без учёта регистра); несколько — человек выберет кнопкой.
    """
    num = normalize_number(number)
    if num:
        root = find_project_root(svc, num)
        if root:
            return [root]
    words = [w for w in re.findall(r"[\wÀ-ÿА-Яа-яЁё'-]+", (hint or "").casefold()) if len(w) > 1]
    key = [w for w in words if w not in STOP] or words
    if not key:
        return []
    longest = max(key, key=len)
    found = {}
    for f in _search_folders(svc, longest):
        name = f["name"].strip()
        if ROOT_RE.match(name) and all(w in name.casefold() for w in key):
            found[f["id"]] = f
    return sorted(found.values(), key=lambda f: f["name"])[:8]


def download(svc, fid: str, path: pathlib.Path) -> None:
    from googleapiclient.http import MediaIoBaseDownload

    req = svc.files().get_media(fileId=fid, supportsAllDrives=True)
    with io.FileIO(str(path), "wb") as fh:
        dl = MediaIoBaseDownload(fh, req, chunksize=20 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()


# --- обработка файлов ---------------------------------------------------------------------------

def to_jpeg(src: pathlib.Path, dst: pathlib.Path, max_px: int = MAX_PX) -> pathlib.Path:
    """HEIC/PNG/JPG → JPEG с учётом поворота из EXIF. На Mac — sips, иначе Pillow."""
    if shutil.which("sips"):
        subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(max_px), str(src), "--out", str(dst)],
                       check=True, capture_output=True, timeout=120)
        return dst
    from PIL import Image, ImageOps

    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((max_px, max_px))
        im.save(dst, "JPEG", quality=82)
    return dst


def pdf_text(path: pathlib.Path) -> list[str]:
    """Текст PDF по страницам (pdftotext). Пусто — скан без текста."""
    try:
        out = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, timeout=300, check=True)
    except (OSError, subprocess.SubprocessError) as err:
        logging.warning("Сценарии: pdftotext не сработал для %s: %s", path.name, err)
        return []
    pages = out.stdout.decode("utf-8", "ignore").split("\f")
    return pages[:-1] if pages and not pages[-1].strip() else pages


def pdf_pages(path: pathlib.Path, pages: list[int], out_dir: pathlib.Path) -> list[tuple[int, pathlib.Path]]:
    """Страницы PDF картинками (pdftoppm), номера с 1."""
    res = []
    for n in pages:
        prefix = out_dir / f"{path.stem[:40]}_p{n}"
        try:
            subprocess.run(["pdftoppm", "-f", str(n), "-l", str(n), "-r", "70", "-jpeg", "-singlefile",
                            str(path), str(prefix)], capture_output=True, timeout=180, check=True)
            res.append((n, prefix.with_suffix(".jpg")))
        except (OSError, subprocess.SubprocessError) as err:
            logging.warning("Сценарии: pdftoppm не сработал (%s, стр. %s): %s", path.name, n, err)
    return [(n, p) for n, p in res if p.exists()]


ALBUM_KEYS = ("demoli", "демонтаж", "layout", "планиров", "furniture", "мебел", "floor plan", "plan", "zoning")


def album_pages(pages_text: list[str]) -> list[int]:
    """До 6 полезных страниц альбома: демонтаж, планировка, расстановка мебели."""
    scored = [(sum(t.lower().count(k) for k in ALBUM_KEYS), i + 1) for i, t in enumerate(pages_text)]
    best = [n for s, n in sorted(scored, key=lambda x: (-x[0], x[1])) if s > 0][:MAX_ALBUM_PAGES]
    if not best:
        best = list(range(2, min(len(pages_text), MAX_ALBUM_PAGES + 1) + 1))
    return sorted(best)


def video_frames(path: pathlib.Path, out_dir: pathlib.Path, n: int = 3) -> tuple[float, list[pathlib.Path]]:
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    str(path)], capture_output=True, timeout=60, check=True).stdout or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0.0, []
    frames = []
    for i in range(n):
        t = dur * (i + 1) / (n + 1)
        out = out_dir / f"{path.stem[:40]}_f{i + 1}.jpg"
        try:
            subprocess.run(["ffmpeg", "-y", "-ss", f"{t:.1f}", "-i", str(path), "-frames:v", "1",
                            "-vf", f"scale='min({MAX_PX},iw)':-2", str(out)], capture_output=True, timeout=120, check=True)
            frames.append(out)
        except (OSError, subprocess.SubprocessError):
            pass
    return dur, [f for f in frames if f.exists()]


def pick_evenly(items: list, n: int) -> list:
    if len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


# --- материалы проекта ----------------------------------------------------------------------------

@dataclass
class Materials:
    number: str
    root: dict
    texts: list[tuple[str, str]] = field(default_factory=list)  # (заголовок, текст)
    images: list[tuple[str, pathlib.Path]] = field(default_factory=list)  # (подпись со ссылкой, jpeg)
    files: list[str] = field(default_factory=list)  # «папка / файл → ссылка»
    flags: dict = field(default_factory=dict)
    fingerprint: dict = field(default_factory=dict)  # id → modifiedTime

    def file(self, folder: str, f: dict) -> str:
        line = f"{folder} / {f['name']} → {file_link(f['id'])}"
        self.files.append(line)
        self.fingerprint[f["id"]] = f.get("modifiedTime", "")
        return line


def fingerprint(svc, root: dict) -> dict:
    """Быстрая проверка без скачивания: {id: modifiedTime} нужных папок проекта."""
    fp: dict = {}

    def walk(folder, depth=0):
        for f in children(svc, folder["id"]):
            if f["mimeType"] == FOLDER:
                if depth < 3:
                    walk(f, depth + 1)
            else:
                fp[f["id"]] = f.get("modifiedTime", "")

    for top in ("Technical information", "Administrative information"):
        sub = child(svc, root, top)
        if sub:
            walk(sub)
    return fp


def collect(svc, root: dict, transcriber=None) -> Materials:
    """Скачивает и готовит материалы для паспорта. Временные файлы — data/content/tmp/<номер>."""
    m = Materials(root_number(root), root)
    work = WORK / m.number
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    tech = child(svc, root, "Technical information")
    design = child(svc, tech, "Design")
    admin = child(svc, root, "Administrative information")

    def files_in(folder):
        return [f for f in children(svc, folder["id"]) if f["mimeType"] != FOLDER] if folder else []

    def ext(f):
        return f["name"].lower().rsplit(".", 1)[-1] if "." in f["name"] else ""

    # Бриф, обмерный план, планировки — текст
    layout = child(svc, design, "Layout and TS")
    for f in files_in(layout):
        line = m.file("Layout and TS", f)
        if ext(f) == "pdf":
            p = work / f"brief_{f['id']}.pdf"
            download(svc, f["id"], p)
            text = "\n".join(f"[стр. {i}]\n{t.strip()}" for i, t in enumerate(pdf_text(p), 1) if t.strip())
            if text:
                m.texts.append((f"Бриф / планировки: {line}", text[:20000]))
            else:  # скан — первые 2 страницы картинками
                for n, img in pdf_pages(p, [1, 2], work):
                    m.images.append((f"{line}, стр. {n}", img))

    # Финальный альбом — текст + до 6 страниц картинками
    album = child(svc, design, "Project and scope")
    for f in files_in(album):
        line = m.file("Project and scope of work", f)
        if ext(f) != "pdf":
            continue
        p = work / f"album_{f['id']}.pdf"
        download(svc, f["id"], p)
        pages = pdf_text(p)
        text = "\n".join(f"[стр. {i}] {t.strip()[:1500]}" for i, t in enumerate(pages, 1) if t.strip())
        m.texts.append((f"Альбом: {line} (страниц {len(pages)})", text[:25000]))
        for n, img in pdf_pages(p, album_pages(pages), work):
            m.images.append((f"Альбом {f['name']}, стр. {n} → {file_link(f['id'])}", img))
        p.unlink(missing_ok=True)

    # Рендеры
    renders = child(svc, design, "Final renders")
    rfiles = [f for f in files_in(renders) if ext(f) in IMG_EXT]
    for f in rfiles:
        m.file("Final renders", f)
    for f in pick_evenly(rfiles, MAX_RENDERS):
        src = work / f"r_{f['id']}.{ext(f)}"
        download(svc, f["id"], src)
        m.images.append((f"Рендер {f['name']} → {file_link(f['id'])}", to_jpeg(src, src.with_suffix(".jpg"))))
    m.flags["renders"] = len(rfiles)
    if renders:
        m.files.append(f"Папка Final renders → {folder_link(renders['id'])}")

    # Фото и видео «до»
    fix = child(svc, design, "Photo-Video Fixation")
    photos, videos = [], []
    for sub in (children(svc, fix["id"]) if fix else []):
        if sub["mimeType"] != FOLDER:
            continue
        sfiles = files_in(sub)
        ph = [f for f in sfiles if ext(f) in IMG_EXT]
        for f in ph:
            m.file(f"Photo-Video Fixation / {sub['name'].strip()}", f)
        photos += [(sub["name"].strip(), f) for f in pick_evenly(ph, PHOTOS_PER_FOLDER)]
        for f in sfiles:
            if ext(f) in VIDEO_EXT:
                m.file(f"Photo-Video Fixation / {sub['name'].strip()}", f)
                videos.append((sub["name"].strip(), f))
    for label, f in pick_evenly(photos, MAX_PHOTOS):
        src = work / f"b_{f['id']}.{ext(f)}"
        download(svc, f["id"], src)
        m.images.append((f"Фото до ({label}) {f['name']} → {file_link(f['id'])}", to_jpeg(src, src.with_suffix(".jpg"))))
    for label, f in videos[:MAX_VIDEOS]:
        if int(f.get("size") or 0) > MAX_VIDEO_BYTES:
            continue
        src = work / f"v_{f['id']}.{ext(f)}"
        download(svc, f["id"], src)
        dur, frames = video_frames(src, work)
        for i, fr in enumerate(frames, 1):
            m.images.append((f"Видео до ({label}) {f['name']}, кадр {i} из {len(frames)}, длительность {dur:.0f} с → "
                             f"{file_link(f['id'])}", fr))
        if transcriber is not None:
            try:
                text, _ = transcriber.transcribe(str(src))
                if text:
                    m.texts.append((f"Звук видео {f['name']}", text[:4000]))
            except Exception:  # noqa: BLE001
                logging.exception("Сценарии: не расшифровал звук видео")
        src.unlink(missing_ok=True)
    m.flags["photos_before"] = len(photos)

    # Договор на дизайн: расторжение по файлу Termination, первые 2 страницы картинками
    d02 = child(svc, admin, "02 Design")
    contract = child(svc, d02, "Contract")
    cfiles = files_in(contract)
    m.flags["termination"] = any("terminat" in f["name"].casefold() for f in cfiles)
    for f in cfiles:
        line = m.file("Contract", f)
        if ext(f) == "pdf" and "terminat" not in f["name"].casefold() and not m.flags.get("contract_read"):
            p = work / f"c_{f['id']}.pdf"
            download(svc, f["id"], p)
            for n, img in pdf_pages(p, [1, 2], work):
                m.images.append((f"Договор {line}, стр. {n}", img))
            m.flags["contract_read"] = True

    # Комплектация и стройка: есть ли договоры, фотопоток, таймлайн (только список файлов)
    for key, name in (("equipment", "03 Equipment"), ("construction", "04 Construction")):
        folder = child(svc, admin, name)
        fl = []
        if folder:
            stack = [folder]
            while stack:
                cur = stack.pop()
                for f in children(svc, cur["id"]):
                    (stack.append(f) if f["mimeType"] == FOLDER else fl.append(f))
        for f in fl[:40]:
            m.file(name, f)
        m.flags[key] = len(fl)
    return m


def cleanup(number: str) -> None:
    shutil.rmtree(WORK / number.upper(), ignore_errors=True)
