"""Временная почта для отдельного канала Discord (сервис catchmail.io).

Адрес создаётся сразу и без регистрации, пароль не нужен. Бот следит за ящиком и
присылает письма и коды в канал. Состояние хранится в самих сообщениях канала
(адрес и срок), поэтому после перезапуска бота ничего не теряется.
"""
import asyncio
import html as htmllib
import json
import os
import re
import secrets
import string
import time

import aiohttp
import discord

API = os.environ.get("MAIL_API", "https://api.catchmail.io").rstrip("/")
DOMAIN = os.environ.get("MAIL_DOMAIN", "catchmail.io")
LIFETIME = 30 * 24 * 3600         # сколько бот следит за ящиком, секунд
POLL_PAUSE = 5                     # пауза между кругами проверки
MIN_INTERVAL = 21                  # у сервиса лимит: 1 запрос в 20 секунд с одного IP
MAX_ACTIVE = 10                    # максимум ящиков одновременно
MAIL_CHANNEL_ID = int(os.environ.get("MAIL_CHANNEL_ID", "0") or 0)

PANEL_PREFIX = "📬 **Временная почта"
PANEL_TEXT = (
    "📬 **Временная почта**\n"
    "Нажми кнопку: бот выдаст адрес. Письма и коды придут сюда сами (обычно в течение пары минут).\n"
    f"-# Работает на {DOMAIN}: https://{DOMAIN}"
)

RE_ADDR = re.compile(r"Почта: `([^`]+)`")
RE_EXP = re.compile(r"<t:(\d+):F>")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

_client = None
_started = False
_channel_id = 0
_session = None
_active = {}   # адрес -> {"expires", "channel_id", "message_id"}
_seen = {}     # адрес -> множество id уже показанных писем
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


def box_text(address, expires):
    return (
        f"📧 Почта: `{address}`\n"
        f"⏳ Слежу до: <t:{expires}:F> (<t:{expires}:R>)\n"
        "-# Пароль не нужен. Ящик общедоступный: не используй его для важных аккаунтов. "
        f"Письма хранятся до 7 дней. Работает на {DOMAIN}: https://{DOMAIN}"
    )


def parse_box(content):
    a, e = RE_ADDR.search(content or ""), RE_EXP.search(content or "")
    if a and e:
        return a.group(1), int(e.group(1))
    return None


def strip_html(text):
    text = re.sub(r"<(script|style).*?</\1>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", htmllib.unescape(text)).strip()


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
    text = (body.get("text") or "").strip() if isinstance(body, dict) else str(body).strip()
    if not text and isinstance(body, dict):
        text = strip_html(body.get("html") or "")
    return {"sender": str(sender), "subject": detail.get("subject") or "", "text": text}


def mail_embed(info):
    embed = discord.Embed(
        title=(info["subject"] or "(без темы)")[:250],
        description=(info["text"][:1800] or "(пустое письмо)"),
        color=0x5865F2,
    )
    embed.add_field(name="От", value=(info["sender"] or "—")[:200], inline=True)
    codes = find_codes(info["subject"], info["text"])
    if codes:
        embed.add_field(name="🔑 Код", value=" · ".join(f"`{c}`" for c in codes), inline=True)
    return embed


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
    await ch.send(content=f"📬 Новое письмо для `{address}`", embed=mail_embed(message_info(detail)),
                  reference=ref, allowed_mentions=_no_mentions)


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
                _seen[address].add(m["id"])
                await post_new_mail(address, info, await get_message(address, m["id"]))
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
        await interaction.followup.send(f"✅ Почта создана: {msg.jump_url}", ephemeral=True)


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
            embeds = [mail_embed(message_info(await get_message(address, m["id"]))) for m in msgs[:2]]
        except Exception as e:
            await interaction.followup.send(f"❌ Не удалось проверить: `{e}`", ephemeral=True)
            return
        lines = "\n".join(f"• {str(m.get('from') or '')[:60]} — {str(m.get('subject') or '(без темы)')[:80]}"
                          for m in msgs[:10])
        await interaction.followup.send(f"Письма для `{address}` (всего {len(msgs)}):\n{lines}",
                                        embeds=embeds, ephemeral=True)

    @discord.ui.button(label="Остановить", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="mail:delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        box = parse_box(interaction.message.content)
        if not box:
            await interaction.followup.send("Эта почта уже остановлена.", ephemeral=True)
            return
        address = box[0]
        _active.pop(address, None)
        _seen.pop(address, None)
        await interaction.message.edit(content=f"🗑️ Наблюдение за `{address}` остановлено.", view=None)
        await interaction.followup.send("Готово, больше слежу за этим адресом не буду.", ephemeral=True)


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
            has_panel = True
        box = parse_box(m.content)
        if box and box[0] not in _active:
            _active[box[0]] = {"expires": box[1], "channel_id": channel.id, "message_id": m.id}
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
