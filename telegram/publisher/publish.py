#!/usr/bin/env python3
"""Публикация постов канала @MedFitnes по расписанию.

Берёт из telegram/schedule/posts.json самый ранний пост со статусом "pending",
у которого дата и время уже наступили (по Москве), публикует его в канал.
Перед отправкой фиксирует попытку в origin/main; неопределённый результат
блокирует повторную отправку до сверки. За один запуск — один пост.

Если у поста есть audio_file или video_file (путь от папки telegram/), после
карточки отдельным сообщением уходит аудио (название = заголовок поста) или
видео. Лимит бота — 50 МБ на файл: видео больше пережимается ffmpeg.
Пережать заранее, вручную: python publish.py shrink <видео.mp4>

Переменные окружения:
  TELEGRAM_BOT_TOKEN — токен бота (секрет репозитория, в коде не хранится)
  TELEGRAM_CHANNEL   — канал, по умолчанию @MedFitnes
  DRY_RUN=1          — только показать, что было бы опубликовано
  POST_ID            — выбрать конкретный пост (время всё равно проверяется)
"""
import datetime as dt
import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

TELEGRAM = Path(__file__).resolve().parents[1]
POSTS = TELEGRAM / "schedule" / "posts.json"
MSK = dt.timezone(dt.timedelta(hours=3))
CAPTION_LIMIT = 1024
FILE_LIMIT = 50 * 1024 * 1024  # лимит Bot API на загрузку файла
SHRINK_TARGET = 48 * 1024 * 1024  # с запасом на контейнер mp4


def api(token, method, data=None, files=None):
    url = f"https://api.telegram.org/bot{token}/{method}"
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in (data or {}).items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
        for k, (name, content) in files.items():
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{name}\"\r\n"
                     f"Content-Type: {ctype}\r\n\r\n").encode() + content + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, body, {"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(url, json.dumps(data or {}).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300 if files else 60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        # 5xx, обрыв или неполный ответ не доказывают, что сообщение не принято.
        if e.code >= 500:
            raise RuntimeError("Telegram: неопределённый результат (HTTP 5xx)") from None
        try:
            result = json.loads(e.read())
        except (ValueError, OSError):
            raise RuntimeError("Telegram: неопределённый ответ HTTP") from None
        if result.get("ok") is not False or result.get("error_code") != e.code:
            raise RuntimeError("Telegram: неопределённый ответ HTTP") from None
        return result


def caption(post):
    text = f"<b>{html.escape(post['title'])}</b>\n\n{html.escape(post['body'].strip())}"
    if len(text) > CAPTION_LIMIT:
        sys.exit(f"Пост {post['id']}: подпись {len(text)} знаков, Telegram принимает до {CAPTION_LIMIT}. Сократите текст.")
    return text


def send(token, channel, post):
    data = {"chat_id": channel, "caption": caption(post), "parse_mode": "HTML"}
    local = post.get("photo_file") and (POSTS.parents[1] / post["photo_file"])
    if local and local.exists():
        return api(token, "sendPhoto", data, files={"photo": (local.name, local.read_bytes())})
    if post.get("photo_file"):
        raise FileNotFoundError(f"Пост {post['id']}: локальная карточка отсутствует.")
    if post.get("photo_url"):
        res = api(token, "sendPhoto", {**data, "photo": post["photo_url"]})
        if res.get("ok") or res.get("error_code") != 400:
            return res
        print(f"Telegram не смог забрать картинку по ссылке ({res.get('description')}), загружаю файлом…")
        with urllib.request.urlopen(post["photo_url"], timeout=60) as r:
            img = r.read()
        return api(token, "sendPhoto", data, files={"photo": (f"post-{post['id']}.jpg", img)})
    return api(token, "sendMessage", {"chat_id": channel, "text": data["caption"], "parse_mode": "HTML"})


def media(post):
    """('audio' | 'video', путь) или None, если у поста нет вложения."""
    for kind in ("audio", "video"):
        if post.get(f"{kind}_file"):
            path = TELEGRAM / post[f"{kind}_file"]
            if not path.exists():
                sys.exit(f"Пост {post['id']}: нет файла {post[f'{kind}_file']}.")
            return kind, path
    return None


def mb(n):
    return f"{n / 1024 / 1024:.1f} МБ"


def duration(path):
    """Длительность в секундах из вывода ffmpeg (ffprobe не обязателен)."""
    err = subprocess.run(["ffmpeg", "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    if not m:
        sys.exit(f"{path.name}: ffmpeg не определил длительность.")
    h, mnt, s = m.groups()
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def shrink_video(path, dest):
    """Пережать видео под лимит бота: H.264 в два прохода с битрейтом, рассчитанным
    под 48 МБ. Разрешение не меняется; звук — AAC 128 кбит/с."""
    if not shutil.which("ffmpeg"):
        sys.exit("Видео больше 50 МБ, а ffmpeg не найден — пережать нечем.")
    audio_kbps = 128
    video_kbps = int(SHRINK_TARGET * 8 / duration(path) / 1000) - audio_kbps
    if video_kbps < 300:
        sys.exit(f"{path.name}: слишком длинное для 50 МБ без заметной потери качества ({video_kbps} кбит/с).")
    common = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-c:v", "libx264", "-preset", "slow",
              "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.5)}k", "-bufsize", f"{video_kbps * 2}k",
              "-pix_fmt", "yuv420p"]
    with tempfile.TemporaryDirectory() as tmp:
        log = str(Path(tmp) / "pass")
        subprocess.run(common + ["-pass", "1", "-passlogfile", log, "-an", "-f", "mp4", os.devnull], check=True)
        subprocess.run(common + ["-pass", "2", "-passlogfile", log, "-c:a", "aac", "-b:a", f"{audio_kbps}k",
                                 "-movflags", "+faststart", str(dest)], check=True)
    if dest.stat().st_size > FILE_LIMIT:
        sys.exit(f"{path.name}: после сжатия {mb(dest.stat().st_size)} — всё ещё больше 50 МБ.")
    print(f"Видео пережато: {mb(path.stat().st_size)} → {mb(dest.stat().st_size)} ({video_kbps} кбит/с).")
    return dest


def send_media(token, channel, post, kind, path):
    if kind == "audio":
        if path.stat().st_size > FILE_LIMIT:
            sys.exit(f"Пост {post['id']}: аудио {mb(path.stat().st_size)} — больше 50 МБ.")
        return api(token, "sendAudio", {"chat_id": channel, "title": post["title"]},
                   files={"audio": (path.name, path.read_bytes())})
    with tempfile.TemporaryDirectory() as tmp:
        if path.stat().st_size > FILE_LIMIT:
            path = shrink_video(path, Path(tmp) / path.name)
        return api(token, "sendVideo", {"chat_id": channel, "supports_streaming": "true"},
                   files={"video": (path.name, path.read_bytes())})


def check():
    """Проверка без публикации: ключ рабочий, бот — админ канала с правом постить."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Нет секрета TELEGRAM_BOT_TOKEN.")
    channel = os.environ.get("TELEGRAM_CHANNEL") or "@MedFitnes"
    me = api(token, "getMe")
    if not me.get("ok"):
        sys.exit(f"Ключ бота не принят Telegram: {me.get('description')}")
    bot = me["result"]
    print(f"Бот: @{bot.get('username')}")
    m = api(token, "getChatMember", {"chat_id": channel, "user_id": bot["id"]})
    if not m.get("ok"):
        sys.exit(f"Бот не видит канал {channel}: {m.get('description')}")
    st = m["result"]
    if st.get("status") == "creator" or (st.get("status") == "administrator" and st.get("can_post_messages")):
        print(f"Бот — администратор {channel} с правом публикации. Всё готово.")
    else:
        sys.exit(f"Бот в {channel} со статусом «{st.get('status')}» без права публикации — сделайте его администратором.")


def due_time(post):
    return dt.datetime.fromisoformat(f"{post['date']}T{post['time']}").replace(tzinfo=MSK)


def repo_git(*args):
    subprocess.run(["git", "-C", str(TELEGRAM.parent), *args], check=True)


def persist(posts, message):
    """Сначала durable Git commit/push, только затем следующий сетевой шаг.

    Без force: конкурентный update origin/main отвергает push. Не повторяем
    отправку после неудачного подтверждения — reservation остаётся на remote.
    """
    POSTS.write_text(json.dumps(posts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    repo_git("add", "telegram/schedule/posts.json")
    repo_git("-c", "user.name=medfitnes-bot",
             "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
             "commit", "-m", message)
    repo_git("push", "origin", "HEAD:refs/heads/main")


def select_due(posts, now, want=""):
    """Не обходим время даже при POST_ID. Вложения ожидают после карточки."""
    queue = []
    for p in posts:
        if want and str(p["id"]) != want:
            continue
        if p["status"] == "pending" or (p["status"] == "published" and p.get("media_state") == "pending"):
            if due_time(p) <= now:
                retry = p.get("retry_after")
                if not retry or dt.datetime.fromisoformat(retry) <= now:
                    queue.append(p)
    return sorted(queue, key=lambda p: (due_time(p), p["id"]))


def report_queue(posts, now):
    pending = [p for p in posts if p["status"] == "pending"]
    blocked = [p["id"] for p in posts if p["status"] in ("publishing", "blocked")
               or p.get("media_state") in ("publishing", "blocked")]
    if pending:
        last = max(due_time(p) for p in pending)
        days = (last.date() - now.date()).days
        print(f"Очередь: {len(pending)}; до {last.date()}, запас {days} дн.")
        if days < 14:
            print("::warning::Запас утверждённых постов менее 14 дней.")
    else:
        print("::warning::Нет утверждённых постов в очереди.")
    if blocked:
        print(f"::error::Требуется сверка Telegram для постов: {blocked}")
    return blocked


def preflight(post):
    """Проверяем карточку, подпись и вложения до резервирования."""
    caption(post)
    if post.get("photo_file"):
        path = TELEGRAM / post["photo_file"]
        if not path.is_file() or not path.stat().st_size:
            sys.exit(f"Пост {post['id']}: отсутствует или пуста карточка {post['photo_file']}.")
    elif not post.get("photo_url"):
        sys.exit(f"Пост {post['id']}: нет изображения.")
    attached = media(post)
    if post.get("media_planned") and not attached:
        sys.exit(f"Пост {post['id']}: запланированное вложение отсутствует.")
    if attached:
        kind, path = attached
        if not path.is_file() or not path.stat().st_size:
            sys.exit(f"Пост {post['id']}: вложение отсутствует или пусто.")
        if path.stat().st_size > FILE_LIMIT and (kind == "audio" or not shutil.which("ffmpeg")):
            sys.exit(f"Пост {post['id']}: вложение превышает лимит, подготовьте заранее.")
    return attached


def attempt(posts, post, field, operation, on_success):
    """At-most-once при неоднозначном ответе; 429 можно повторять по retry_after."""
    label = "карточка" if field == "status" else "вложение"
    post[field] = "publishing"
    # Уникальный идентификатор исключает одинаковый SHA резерва у двух раннеров.
    post["attempt_id" if field == "status" else "media_attempt_id"] = uuid.uuid4().hex
    post["attempted_at" if field == "status" else "media_attempted_at"] = dt.datetime.now(MSK).isoformat(timespec="seconds")
    post.pop("retry_after", None)
    persist(posts, f"MedFitnes: резерв №{post['id']} ({label})")
    try:
        response = operation()
        if response.get("ok") is True:
            result = response["result"]
            on_success(result)
            persist(posts, f"MedFitnes: подтверждение №{post['id']} ({label})")
            return
        # Только явное подтверждение Telegram об отказе допускает повтор.
        code = response.get("error_code")
        if response.get("ok") is not False or not isinstance(code, int) or not 400 <= code < 500:
            raise RuntimeError("Неопределённый ответ Telegram")
    except Exception:
        # На remote остаётся publishing. Не печатаем исключение с URL/токеном.
        sys.exit(f"Пост {post['id']}, {label}: результат неизвестен. Сверить канал; автоматический повтор запрещён.")
    if code == 429:
        delay = max(60, int(response.get("parameters", {}).get("retry_after", 60)))
        post[field] = "pending"
        post["retry_after"] = (dt.datetime.now(MSK) + dt.timedelta(seconds=delay)).isoformat(timespec="seconds")
    else:
        post[field] = "blocked"
        post["error_code" if field == "status" else "media_error_code"] = code
    persist(posts, f"MedFitnes: отказ №{post['id']} ({label}, HTTP {code})")
    sys.exit(f"Пост {post['id']}, {label}: Telegram отказал (HTTP {code}).")


def publish_one(posts, post, attached, token, channel):
    if post["status"] == "pending":
        def card_ok(result):
            published = dt.datetime.fromtimestamp(result["date"], MSK).isoformat(timespec="seconds")
            message_id = result["message_id"]
            post.update(status="published", published_at=published, message_id=message_id)
            if attached:
                post["media_state"] = "pending"
        attempt(posts, post, "status", lambda: send(token, channel, post), card_ok)
        print(f"Опубликовано: https://t.me/{channel.lstrip('@')}/{post['message_id']}")
    if attached and post.get("media_state") == "pending":
        def media_ok(result):
            published = dt.datetime.fromtimestamp(result["date"], MSK).isoformat(timespec="seconds")
            message_id = result["message_id"]
            post.update(media_state="published", media_published_at=published, media_message_id=message_id)
        attempt(posts, post, "media_state", lambda: send_media(token, channel, post, *attached), media_ok)
        print(f"Вложение: https://t.me/{channel.lstrip('@')}/{post['media_message_id']}")


def main():
    if sys.argv[1:2] == ["shrink"]:
        src = Path(sys.argv[2])
        if src.stat().st_size <= FILE_LIMIT:
            return print(f"{src.name}: {mb(src.stat().st_size)} — в лимите, сжимать не нужно.")
        dest = src.with_name(src.stem + "-tg" + src.suffix)
        return shrink_video(src, dest)
    if os.environ.get("CHECK_ONLY") == "1":
        return check()
    posts = json.loads(POSTS.read_text(encoding="utf-8"))
    now = dt.datetime.now(MSK)
    blocked = report_queue(posts, now)
    want = os.environ.get("POST_ID", "").strip()
    queue = select_due(posts, now, want)
    if not queue:
        print(f"{now.isoformat(timespec='minutes')}: публикаций к этому времени нет.")
        if blocked:
            sys.exit("Есть публикации, ожидающие сверки.")
        return
    post = queue[0]
    attached = preflight(post)
    print(f"К публикации: №{post['id']} ({due_time(post).isoformat()}) «{post['title']}»")
    if os.environ.get("DRY_RUN") == "1":
        print("Пробный запуск — в канал ничего не отправлено.\n---\n" + caption(post))
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Нет секрета TELEGRAM_BOT_TOKEN.")
    if os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_REF") != "refs/heads/main":
        sys.exit("Реальная отправка разрешена только из main.")
    channel = os.environ.get("TELEGRAM_CHANNEL") or "@MedFitnes"
    if channel.lower() != "@medfitnes":
        sys.exit("Неверный канал: разрешён только @MedFitnes.")
    # Конкурентные попытки защищены обязательным успешным push резерва.
    publish_one(posts, post, attached, token, channel)
    if blocked:
        sys.exit("Есть публикации, ожидающие сверки.")


if __name__ == "__main__":
    main()
