"""
Расшифровка голосовых и видео из зашифрованного экспорта Telegram-чата.
Запускается на Mac mini.

Установка один раз:
  brew install ffmpeg
  pip install mlx-whisper beautifulsoup4 cryptography

Запуск:
  python3 transcribe_chat_export.py "/путь/к/Telegram Export 2026-12-15 09.57" "ПАРОЛЬ_ЭКСПОРТА"

Результат в папке kb/transcripts:
  transcripts.json            расшифровка каждого голосового и видео
  chat_with_transcripts.txt   весь чат текстом, расшифровки стоят на месте голосовых
"""
import base64, hashlib, hmac, json, os, re, subprocess, sys, tempfile
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

EXPORT, PW = sys.argv[1], sys.argv[2]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "transcripts")
os.makedirs(OUT, exist_ok=True)
MODEL = "mlx-community/whisper-large-v3-turbo"

html_file = [f for f in os.listdir(EXPORT) if f.endswith(".html")][0]
cfg = json.loads(re.search(r'id="tgx-config">(.*?)</script>', open(os.path.join(EXPORT, html_file)).read()).group(1))
master = hashlib.pbkdf2_hmac("sha256", PW.encode(), base64.b64decode(cfg["kdf"]["salt"]), cfg["kdf"]["iterations"], 32)
expand = lambda label: hmac.new(master, label.encode() + b"\x01", hashlib.sha256).digest()
ENC, MAC = expand("TGX1 encryption key"), expand("TGX1 authentication key")
EXP = bytes.fromhex(cfg["export"])
assert hmac.new(MAC, b"TGX1 password check" + EXP, hashlib.sha256).hexdigest() == cfg["kdf"]["check"], "Неверный пароль"


def chunk(fid, n, last):
    txt = open(os.path.join(EXPORT, "data", fid[:2], f"{fid}.{n}.js")).read()
    b = base64.b64decode(re.search(r'"([A-Za-z0-9+/=]+)"\s*\)\s*;?\s*$', txt.strip()).group(1))
    body, tag = b[:-32], b[-32:]
    signed = b"TGX1" + EXP + bytes.fromhex(fid) + n.to_bytes(4, "big") + bytes([1 if last else 0]) + body
    assert hmac.compare_digest(hmac.new(MAC, signed, hashlib.sha256).digest(), tag)
    d = Cipher(algorithms.AES(ENC), modes.CTR(body[:16])).decryptor()
    return d.update(body[16:]) + d.finalize()


def read(fid, chunks):
    return b"".join(chunk(fid, i, i == chunks - 1) for i in range(chunks))


index = json.loads(read(cfg["index"]["id"], cfg["index"]["chunks"]))
files = {r[0]: (r[1], r[3]) for r in index["files"]}
pages = sorted([p for p in files if re.match(r"messages\d*\.html$", p)], key=lambda p: int(re.sub(r"\D", "", p) or 0))
media = [p for p in files if re.match(r"(voice_messages|video_files|round_video_messages)/", p)]
print(f"Страниц чата: {len(pages)}, голосовых и видео: {len(media)}")

import mlx_whisper

done_path = os.path.join(OUT, "transcripts.json")
done = json.load(open(done_path)) if os.path.exists(done_path) else {}
with tempfile.TemporaryDirectory() as tmp:
    for i, p in enumerate(media, 1):
        if p in done:
            continue
        try:
            raw = os.path.join(tmp, "in" + os.path.splitext(p)[1])
            open(raw, "wb").write(read(*files[p]))
            wav = os.path.join(tmp, "a.wav")
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-ac", "1", "-ar", "16000", wav], check=True)
            text = mlx_whisper.transcribe(wav, path_or_hf_repo=MODEL)["text"].strip()
        except Exception as e:
            text = f"[не удалось расшифровать: {e}]"
        done[p] = text
        print(f"{i}/{len(media)} {p}: {text[:80]}")
        json.dump(done, open(done_path, "w"), ensure_ascii=False, indent=1)

lines = []
for page in pages:
    soup = BeautifulSoup(read(*files[page]).decode(), "html.parser")
    who = ""
    for m in soup.select("div.message"):
        if "service" in m.get("class", []):
            lines.append("--- " + m.get_text(" ", strip=True))
            continue
        n = m.select_one(".from_name")
        if n:
            who = n.get_text(strip=True)
        d = m.select_one(".date")
        t = m.select_one(".text")
        parts = [t.get_text("\n", strip=True)] if t else []
        for a in m.select("a[href]"):
            if a["href"] in done:
                parts.append(f"[расшифровка {os.path.basename(a['href'])}] {done[a['href']]}")
        lines.append(f"[{d['title'][:16] if d else ''}] {who}: " + "\n".join(parts))
open(os.path.join(OUT, "chat_with_transcripts.txt"), "w").write("\n".join(lines))
print("Готово:", OUT)
