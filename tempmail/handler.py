"""Временная почта для отдельного канала Discord (сервис catchmail.io).

Адрес создаётся сразу и без регистрации, пароль не нужен. Бот следит за ящиком и
присылает письма и коды в канал. Состояние хранится в самих сообщениях канала
(адрес и срок), поэтому после перезапуска бота ничего не теряется.
"""
import asyncio
import io
import json
import os
import re
import secrets
import string
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit

import aiohttp
import discord

API = os.environ.get("MAIL_API", "https://api.catchmail.io").rstrip("/")
DOMAIN = os.environ.get("MAIL_DOMAIN", "catchmail.io")
LIFETIME = 30 * 24 * 3600         # сколько бот следит за ящиком, секунд
POLL_PAUSE = 5                     # пауза между кругами проверки
MIN_INTERVAL = 21                  # у сервиса лимит: 1 запрос в 20 секунд с одного IP
MAX_ACTIVE = 10                    # максимум ящиков одновременно
PART_LIMIT = 1900                  # длина одного сообщения Discord (максимум 2000)
MAX_PARTS = 5                      # если письмо длиннее, остальное прикладывается файлом
SEND_TRIES = 3                     # попыток переслать письмо, если что-то не получилось
MAIL_CHANNEL_ID = int(os.environ.get("MAIL_CHANNEL_ID", "0") or 0)

PANEL_PREFIX = "📬 **Временная почта"
PANEL_TEXT = (
    "📬 **Временная почта**\n"
    "Нажми кнопку: бот выдаст адрес. Письма целиком, с кодами и ссылками, придут сюда сами (обычно в течение пары минут)."
)

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("MAIL_TZ", "Europe/Samara"))
except Exception:
    TZ = timezone(timedelta(hours=4))

RE_ADDR = re.compile(r"Почта: `([^`]+)`")
RE_EXP = re.compile(r"<t:(\d+):[FR]>")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_client = None
_started = False
_channel_id = 0
_session = None
_active = {}   # адрес -> {"expires", "channel_id", "message_id"}
_seen = {}     # адрес -> множество id уже показанных писем
_fails = {}    # id письма -> сколько раз не получилось переслать
_rl_lock = None
_last_call = 0.0
_no_mentions = discord.AllowedMentions.none()


class RateLimited(Exception):
    def __init__(self, wait):
        super().__init__(f"лимит запросов, ждать {wait} с")
        self.wait = wait


# ---------- запросы к сервису ----------
def session():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session


async def _request(method, path, **kw):
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    async with session().request(method, API + path, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=20), **kw) as r:
        if r.status == 204:
            return None
        raw = await r.text()
        if r.status == 429:
            try:
                wait = int(r.headers.get("Retry-After", "20"))
            except ValueError:
                wait = 20
            raise RateLimited(min(max(wait, 1), 60))
        try:
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        if r.status >= 400:
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("detail") or data.get("message") or "")
            if not detail:
                detail = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw or "")).strip()[:150]
            raise RuntimeError(f"{method} {path}: HTTP {r.status} {detail}".strip())
        return data


async def api(method, path, **kw):
    """Все запросы идут по очереди, не чаще одного раза в MIN_INTERVAL секунд."""
    global _last_call, _rl_lock
    if _rl_lock is None:
        _rl_lock = asyncio.Lock()
    async with _rl_lock:
        for attempt in range(2):
            wait = _last_call + MIN_INTERVAL - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                return await _request(method, path, **kw)
            except RateLimited as e:
                if attempt == 1:
                    raise RuntimeError("сервис просит подождать, попробуй позже")
                await asyncio.sleep(e.wait)
            finally:
                _last_call = time.monotonic()


async def list_mailbox(address):
    data = await api("GET", "/api/v1/mailbox", params={"address": address, "page_size": 50})
    msgs = (data or {}).get("messages") or []
    return sorted(msgs, key=lambda m: m.get("date") or "", reverse=True)


async def get_message(address, mid):
    return await api("GET", f"/api/v1/message/{mid}", params={"mailbox": address})


# ---------- текст и разбор ----------
def new_address():
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(14)) + "@" + DOMAIN


def ru_date(ts):
    dt = datetime.fromtimestamp(ts, TZ)
    return f"{dt.day} {MONTHS[dt.month - 1]} {dt.year}, {dt:%H:%M}"


def box_text(address, expires):
    return (
        f"📧 Почта: `{address}`\n"
        f"⏳ Слежу до: {ru_date(expires)} (<t:{expires}:R>)\n"
        "-# Пароль не нужен. Ящик общедоступный: не используй его для важных аккаунтов. "
        "Письма хранятся до 7 дней."
    )


def parse_box(content):
    a, e = RE_ADDR.search(content or ""), RE_EXP.search(content or "")
    if a and e:
        return a.group(1), int(e.group(1))
    return None


URL_RE = re.compile(r"(https?://[^\s<>\[\]()\"']+)")


def escape_md(text):
    """Чтобы текст письма не ломал оформление и не прятал ссылки. Сами адреса не трогаем."""
    parts = URL_RE.split(text)
    for i in range(0, len(parts), 2):
        t = re.sub(r"([\\*_`~|\[\]])", r"\\\1", parts[i]).replace("<t:", "<\u200bt:")
        parts[i] = re.sub(r"(?m)^(\s*)(#|>|-#)", r"\1\\\2", t)
    return "".join(parts)


def tidy(text):
    text = re.sub(r"[\u200b-\u200f\u00ad\u034f\ufeff]", "", text).replace("\xa0", " ")
    text = re.sub(r"[ \t\r]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class MailHTML(HTMLParser):
    """HTML письма -> текст для Discord: абзацы сохраняются, ссылки остаются на своих местах."""
    BLOCK = {"p", "div", "tr", "table", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
    VOID = {"br", "hr", "img", "meta", "link", "input", "area", "base", "col", "source", "wbr", "embed"}
    SKIP = {"script", "style", "head", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.links = [], []
        self.href, self.label = None, []
        self.hidden = []             # стек тегов внутри скрытого блока

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.hidden:
            if tag not in self.VOID:
                self.hidden.append(tag)
            return
        style = (attrs.get("style") or "").replace(" ", "").lower()
        if tag in self.SKIP or ("display:none" in style and tag not in self.VOID):
            self.hidden.append(tag)
        elif tag == "a":
            self.close_link()
            href = (attrs.get("href") or "").strip()
            if href.lower().startswith(("http://", "https://")):
                self.href = href
        elif tag == "img":
            if self.href:
                self.label.append(attrs.get("alt") or "")
        elif tag in self.BLOCK:
            (self.label if self.href else self.out).append(" " if self.href else "\n")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                while self.hidden.pop() != tag:
                    pass
        elif tag == "a":
            self.close_link()
        elif tag in self.BLOCK and not self.href:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            (self.label if self.href else self.out).append(re.sub(r"\s+", " ", data))

    def close_link(self):
        if not self.href:
            return
        url = self.href.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
        url = url.replace("<", "%3C").replace(">", "%3E")
        label = " ".join("".join(self.label).split()).replace("[", "").replace("]", "")
        self.href, self.label = None, []
        # подпись, похожая на адрес, может вести не туда: тогда показываем настоящий адрес
        if re.search(r"://|www\.|\w\.[a-z]{2,}(/|$)", label, re.I):
            label = ""
        host = urlsplit(url).hostname or ""
        mark = len(self.links)
        self.links.append(f"[{escape_md(label[:100])}]({url}) ({host})" if label else url)
        self.out.append(f" \x00{mark}\x00 ")

    def result(self):
        self.close()
        self.close_link()
        text = escape_md(tidy("".join(self.out)))
        return re.sub("\x00(\\d+)\x00", lambda m: self.links[int(m[1])], text)


def html_to_text(html):
    parser = MailHTML()
    parser.feed((html or "").replace("\x00", ""))
    return parser.result()


def split_parts(text, limit=PART_LIMIT):
    """Делит длинный текст на куски по строкам и пробелам, не разрывая ссылки."""
    parts, cur = [], ""
    for token in re.findall(r"\[[^\n]*?\]\(https?://[^\s()]*\)|\n|[^\S\n]+|[^\s\[]+|\[", text):
        if len(cur) + len(token) > limit and cur:
            cut = cur.rfind("\n")
            if cut > limit // 2 and token != "\n":
                parts.append(cur[:cut])
                cur = cur[cut + 1:]
            if len(cur) + len(token) > limit:
                parts.append(cur)
                cur = ""
        while len(token) > limit:
            parts.append(token[:limit])
            token = token[limit:]
        cur += token
    parts.append(cur)
    return [p.strip() for p in parts if p.strip()]


def find_codes(*texts):
    found = []
    for t in texts:
        for c in re.findall(r"\b\d{4,8}\b", t or ""):
            if c not in found:
                found.append(c)
    return found[:3]


def message_info(detail):
    sender = detail.get("from") or ""
    if isinstance(sender, dict):
        name, addr = sender.get("name") or "", sender.get("address") or ""
        sender = f"{name} <{addr}>".strip() if name else addr
    body = detail.get("body") or {}
    if not isinstance(body, dict):
        body = {"text": str(body)}
    plain = (body.get("text") or "").strip()
    rich = html_to_text(body.get("html")) if body.get("html") else ""   # в HTML есть ссылки из кнопок
    return {"sender": str(sender), "subject": detail.get("subject") or "",
            "text": rich or escape_md(tidy(plain)),
            "plain": rich or tidy(plain)}


def mail_parts(address, info):
    """Письмо целиком: список сообщений и остаток (если не поместилось)."""
    lines = [f"📧 Почта: `{address}`"]
    clean = re.sub(r"\[[^\n]*?\]\(https?://[^\s)]*\)|https?://\S+", " ", info["plain"])
    codes = find_codes(info["subject"], clean)
    if codes:
        label = "Код" if len(codes) == 1 else "Коды"
        lines.append(f"🔑 {label}: " + ", ".join(f"`{c}`" for c in codes))
    meta = " · ".join(x for x in (f"От: {info['sender']}" if info["sender"] else "",
                                  f"Тема: {info['subject']}" if info["subject"] else "") if x)
    if meta:
        lines.append(f"-# {escape_md(' '.join(meta.split())[:200])}")
    parts = split_parts("\n".join(lines) + "\n\n" + (info["text"] or "(пустое письмо)"))
    return parts[:MAX_PARTS], "\n".join(parts[MAX_PARTS:])


async def send_mail(send, address, info, ephemeral=False, **first):
    """Отправляет письмо через send(); first — параметры только для первого сообщения."""
    private = {"ephemeral": True} if ephemeral else {}
    parts, rest = mail_parts(address, info)
    for i, part in enumerate(parts):
        await send(content=part, suppress_embeds=True, allowed_mentions=_no_mentions, **private, **(first if i == 0 else {}))
    if rest:
        await send(content="-# Письмо длинное, продолжение в файле.",
                   file=discord.File(io.BytesIO(rest.encode("utf-8")), filename="letter.txt"), **private)


# ---------- наблюдение за ящиками ----------
async def expire_box(address, info):
    _active.pop(address, None)
    _seen.pop(address, None)
    try:
        ch = _client.get_channel(info["channel_id"]) or await _client.fetch_channel(info["channel_id"])
        msg = await ch.fetch_message(info["message_id"])
        await msg.edit(content=f"⌛ Наблюдение за `{address}` закончилось.", view=None)
    except Exception:
        pass


async def post_new_mail(address, info, detail):
    ch = _client.get_channel(info["channel_id"]) or await _client.fetch_channel(info["channel_id"])
    ref = discord.MessageReference(message_id=info["message_id"], channel_id=info["channel_id"],
                                   fail_if_not_exists=False)
    await send_mail(ch.send, address, message_info(detail), reference=ref)


async def poll_once():
    for address, info in list(_active.items()):
        if info["expires"] <= time.time():
            await expire_box(address, info)
            continue
        try:
            msgs = await list_mailbox(address)
            if address not in _seen:          # после перезапуска старые письма не пересылаем
                _seen[address] = {m["id"] for m in msgs}
                continue
            for m in reversed(msgs):          # от старых к новым
                if m["id"] in _seen[address]:
                    continue
                try:
                    await post_new_mail(address, info, await get_message(address, m["id"]))
                except Exception:
                    _fails[m["id"]] = _fails.get(m["id"], 0) + 1
                    if _fails[m["id"]] < SEND_TRIES:
                        raise               # попробуем ещё раз на следующем круге
                    print(f"⚠️ tempmail: письмо {m['id']} не переслано после {SEND_TRIES} попыток")
                _fails.pop(m["id"], None)
                _seen.setdefault(address, set()).add(m["id"])
        except Exception as e:
            print(f"⚠️ tempmail: ошибка проверки {address}: {e}")


async def poll_loop():
    while True:
        try:
            await poll_once()
        except Exception as e:
            print(f"⚠️ tempmail: ошибка цикла: {e}")
        await asyncio.sleep(POLL_PAUSE)


# ---------- кнопки ----------
class MailPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Создать почту", emoji="📧", style=discord.ButtonStyle.success, custom_id="mail:create")
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if len(_active) >= MAX_ACTIVE:
            await interaction.followup.send(f"❌ Достигнут лимит ящиков ({MAX_ACTIVE}). Удали ненужные.", ephemeral=True)
            return
        address = new_address()
        expires = int(time.time()) + LIFETIME
        msg = await interaction.channel.send(box_text(address, expires), view=MailBoxView(),
                                             suppress_embeds=True, allowed_mentions=_no_mentions)
        _active[address] = {"expires": expires, "channel_id": msg.channel.id, "message_id": msg.id}
        _seen[address] = set()
        await interaction.followup.send(f"✅ Почта создана: `{address}`", ephemeral=True)


class MailBoxView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Проверить письма", emoji="📥", style=discord.ButtonStyle.primary, custom_id="mail:check")
    async def check(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        box = parse_box(interaction.message.content)
        if not box:
            await interaction.followup.send("Эта почта уже удалена.", ephemeral=True)
            return
        address = box[0]
        try:
            msgs = await list_mailbox(address)
            if not msgs:
                await interaction.followup.send("Писем пока нет.", ephemeral=True)
                return
            for m in msgs[:2]:
                detail = await get_message(address, m["id"])
                await send_mail(interaction.followup.send, address, message_info(detail), ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Не удалось проверить: `{e}`", ephemeral=True)
            return
        if len(msgs) > 2:
            await interaction.followup.send(f"-# Всего писем: {len(msgs)}, показаны последние 2.", ephemeral=True)

    @discord.ui.button(label="Остановить", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="mail:delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        # один быстрый ответ: сразу заменяем сообщение (без «бот думает» и без запросов к почтовому сервису)
        box = parse_box(interaction.message.content)
        if not box:
            await interaction.response.send_message("Эта почта уже остановлена.", ephemeral=True)
            return
        address = box[0]
        _active.pop(address, None)
        _seen.pop(address, None)
        await interaction.response.edit_message(content=f"🗑️ Наблюдение за `{address}` остановлено.", view=None)


# ---------- подключение к боту ----------
def find_channel():
    if MAIL_CHANNEL_ID:
        return _client.get_channel(MAIL_CHANNEL_ID)
    for guild in _client.guilds:
        for ch in guild.text_channels:
            name = ch.name.lower()
            if "почт" in name or "mail" in name:
                return ch
    return None


def is_mail_channel(channel):
    return bool(_channel_id) and channel.id == _channel_id


async def post_panel(channel):
    await channel.send(PANEL_TEXT, view=MailPanelView(), suppress_embeds=True, allowed_mentions=_no_mentions)


async def scan_channel(channel):
    has_panel = False
    async for m in channel.history(limit=300):
        if m.author.id != _client.user.id:
            continue
        if m.content.startswith(PANEL_PREFIX):
            if not has_panel and m.content != PANEL_TEXT:      # обновляем старый текст панели
                try:
                    await m.edit(content=PANEL_TEXT, view=MailPanelView())
                except Exception as e:
                    print(f"⚠️ tempmail: не удалось обновить панель: {e}")
            has_panel = True
            continue
        box = parse_box(m.content)
        if box:
            address, expires = box
            if address not in _active:
                _active[address] = {"expires": expires, "channel_id": channel.id, "message_id": m.id}
            new_text = box_text(address, expires)
            if expires > time.time() and m.content != new_text:  # приводим старые сообщения к новому виду
                try:
                    await m.edit(content=new_text, view=MailBoxView())
                except Exception as e:
                    print(f"⚠️ tempmail: не удалось обновить сообщение ящика: {e}")
    if not has_panel:
        await post_panel(channel)


async def setup(client):
    global _client, _started, _channel_id
    if _started:
        return
    _client = client
    channel = find_channel()
    if channel is None:
        print("⚠️ tempmail: канал для почты не найден (назови его со словом «почта» или задай MAIL_CHANNEL_ID)")
        return
    _started = True
    _channel_id = channel.id
    client.add_view(MailPanelView())
    client.add_view(MailBoxView())
    try:
        await scan_channel(channel)
    except Exception as e:
        print(f"⚠️ tempmail: не удалось прочитать канал: {e}")
    asyncio.create_task(poll_loop())
    print(f"📧 tempmail запущен в канале #{channel.name}, активных ящиков: {len(_active)}")


async def on_message(message):
    if message.author.bot:
        return
    if message.content.strip().lower() in ("!почта", "!mail", "!panel"):
        await post_panel(message.channel)
