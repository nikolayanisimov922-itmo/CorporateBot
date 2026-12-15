"""
Скачивает материалы проекта для пробного сценария.
На Диске ничего не меняется, только чтение.

Запуск:
  python3 download_project.py 356

Результат: папка ~/content-bot/356_materials
"""
import io
import os
import subprocess
import sys

from googleapiclient.http import MediaIoBaseDownload

from drive_bot_test import get_service, FOLDER

PHOTOS_PER_FOLDER = 5      # сколько фото "до" брать из каждой папки "фото ..."
RENDER_MAX_PX = 2000       # уменьшение рендеров по длинной стороне
PHOTO_MAX_PX = 1600        # уменьшение фото "до"


def children(svc, parent_id):
    out, page = [], None
    while True:
        res = svc.files().list(
            q=f"'{parent_id}' in parents and trashed=false",
            includeItemsFromAllDrives=True, supportsAllDrives=True,
            fields="nextPageToken, files(id,name,mimeType,size)",
            orderBy="name", pageSize=500, pageToken=page,
        ).execute()
        out += res.get("files", [])
        page = res.get("nextPageToken")
        if not page:
            return out


def child(svc, parent_id, contains):
    for f in children(svc, parent_id):
        if contains.lower() in f["name"].lower():
            return f
    return None


def find_project_root(svc, number):
    q = f"mimeType='{FOLDER}' and name contains '{number}' and trashed=false"
    res = svc.files().list(
        q=q, corpora="allDrives", includeItemsFromAllDrives=True,
        supportsAllDrives=True, fields="files(id,name)", pageSize=50,
    ).execute()
    for f in res.get("files", []):
        if f["name"].startswith(f"{number} ") and "Design" not in f["name"]:
            return f
    return None


def download(svc, file_id, path):
    req = svc.files().get_media(fileId=file_id, supportsAllDrives=True)
    with io.FileIO(path, "wb") as fh:
        dl = MediaIoBaseDownload(fh, req, chunksize=20 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()


def to_jpeg(src, dst, max_px):
    subprocess.run(
        ["sips", "-s", "format", "jpeg", "-Z", str(max_px), src, "--out", dst],
        check=True, capture_output=True,
    )
    os.remove(src)


def pick_evenly(items, n):
    if len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def main(number):
    svc = get_service()
    root = find_project_root(svc, number)
    if not root:
        print("Папка проекта не найдена")
        return
    print(f"Проект: {root['name']}")

    out = os.path.expanduser(f"~/content-bot/{number}_materials")
    os.makedirs(out, exist_ok=True)

    tech = child(svc, root["id"], "Technical information")
    design = child(svc, tech["id"], "Design")
    admin = child(svc, root["id"], "Administrative information")

    def grab_all(folder, sub, convert_px=None, only_ext=None):
        if not folder:
            return
        os.makedirs(os.path.join(out, sub), exist_ok=True)
        for f in children(svc, folder["id"]):
            if f["mimeType"] == FOLDER:
                continue
            ext = f["name"].lower().rsplit(".", 1)[-1]
            if only_ext and ext not in only_ext:
                continue
            path = os.path.join(out, sub, f["name"])
            print(f"  скачиваю {sub}/{f['name']}")
            download(svc, f["id"], path)
            if convert_px and ext in ("jpg", "jpeg", "png", "heic", "bmp"):
                base = os.path.splitext(path)[0]
                tmp = path + ".src"
                os.rename(path, tmp)
                to_jpeg(tmp, base + ".jpg", convert_px)

    print("Бриф и планировки")
    grab_all(child(svc, design["id"], "Layout and TS"), "01_brief_layout", only_ext={"pdf"})

    print("Финальный альбом")
    grab_all(child(svc, design["id"], "Project and scope"), "02_album", only_ext={"pdf"})

    print("Рендеры")
    grab_all(child(svc, design["id"], "Final renders"), "03_renders", convert_px=RENDER_MAX_PX)

    print("Договор")
    d02 = child(svc, admin["id"], "02 Design") if admin else None
    grab_all(child(svc, d02["id"], "Contract") if d02 else None, "04_contract", only_ext={"pdf"})

    print("Фото до")
    fix = child(svc, design["id"], "Photo-Video Fixation")
    if fix:
        before_dir = os.path.join(out, "05_before")
        os.makedirs(before_dir, exist_ok=True)
        for sub in children(svc, fix["id"]):
            if sub["mimeType"] != FOLDER:
                continue
            name = sub["name"].strip().lower()
            if not (name.startswith("фото") or name.startswith("панорама") or name.startswith("photo")):
                continue
            files = [f for f in children(svc, sub["id"]) if f["mimeType"] != FOLDER
                     and f["name"].lower().rsplit(".", 1)[-1] in ("heic", "jpg", "jpeg", "png")]
            for f in pick_evenly(files, PHOTOS_PER_FOLDER):
                label = sub["name"].strip().replace(" ", "_")
                tmp = os.path.join(before_dir, f"{label}__{f['name']}.src")
                print(f"  скачиваю {sub['name'].strip()}/{f['name']}")
                download(svc, f["id"], tmp)
                to_jpeg(tmp, os.path.join(before_dir, f"{label}__{os.path.splitext(f['name'])[0]}.jpg"), PHOTO_MAX_PX)

    print(f"\nГотово. Всё лежит в {out}")
    total = 0
    for dp, _, fs in os.walk(out):
        for fn in fs:
            total += os.path.getsize(os.path.join(dp, fn))
    print(f"Общий размер: {total // (1024 * 1024)} МБ")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Укажи номер проекта, например: python3 download_project.py 356")
    else:
        main(sys.argv[1])
