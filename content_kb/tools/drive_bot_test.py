"""
Проверка доступа бота к Google Диску через почту bot@.

Первый запуск: откроется браузер, войти под bot@ и разрешить доступ.
После этого рядом появится token.json, дальше вход не нужен.

Запуск:
  pip3 install google-api-python-client google-auth-oauthlib
  python3 drive_bot_test.py            # список общих дисков
  python3 drive_bot_test.py 385        # дерево папки проекта, где в названии есть 385
"""
import os
import sys

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",  # читать все диски, к которым есть доступ
    "https://www.googleapis.com/auth/drive.file",      # создавать свои файлы, например документы со сценариями
]
HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET = os.path.join(HERE, "client_secret.json")
TOKEN = os.path.join(HERE, "token.json")
FOLDER = "application/vnd.google-apps.folder"


def get_service():
    creds = None
    if os.path.exists(TOKEN):
        creds = Credentials.from_authorized_user_file(TOKEN, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN, "w") as f:
            f.write(creds.to_json())
    return build("drive", "v3", credentials=creds)


def list_shared_drives(svc):
    res = svc.drives().list(pageSize=100).execute()
    drives = res.get("drives", [])
    print(f"Общих дисков доступно: {len(drives)}")
    for d in drives:
        print(f"  {d['name']}  id={d['id']}")


def find_folders(svc, needle):
    q = f"mimeType='{FOLDER}' and name contains '{needle}' and trashed=false"
    res = svc.files().list(
        q=q, corpora="allDrives", includeItemsFromAllDrives=True,
        supportsAllDrives=True, fields="files(id,name)", pageSize=50,
    ).execute()
    return res.get("files", [])


def print_tree(svc, folder_id, depth=0, max_depth=4):
    page = None
    while True:
        res = svc.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            includeItemsFromAllDrives=True, supportsAllDrives=True,
            fields="nextPageToken, files(id,name,mimeType,size)",
            orderBy="folder,name", pageSize=200, pageToken=page,
        ).execute()
        for f in res.get("files", []):
            is_dir = f["mimeType"] == FOLDER
            mark = "[папка] " if is_dir else ""
            print("    " * depth + f"{mark}{f['name']}")
            if is_dir and depth < max_depth:
                print_tree(svc, f["id"], depth + 1, max_depth)
        page = res.get("nextPageToken")
        if not page:
            break


if __name__ == "__main__":
    svc = get_service()
    if len(sys.argv) == 1:
        list_shared_drives(svc)
    else:
        folders = find_folders(svc, sys.argv[1])
        if not folders:
            print("Папка не найдена. Проверь, что у bot@ есть доступ к этому диску.")
        for fo in folders:
            print(f"\n=== {fo['name']} ===")
            print_tree(svc, fo["id"])
