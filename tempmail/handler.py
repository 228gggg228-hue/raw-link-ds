"""Временная почта на 7 дней (сервис mail.tm) для отдельного канала Discord.

Состояние хранится в самих сообщениях канала (адрес, пароль, срок), поэтому после
перезапуска бота ничего не теряется: он перечитывает канал и продолжает работу.
"""
import asyncio
import html as htmllib
import json
import os
import random
import re
import secrets
import string
import time

import aiohttp
import discord

API = os.environ.get("MAIL_API", "https://api.mail.tm").rstrip("/")
SERVICE = API.split("//", 1)[-1].replace("api.", "", 1)   # например mail.tm
LIFETIME = 7 * 24 * 3600          # срок жизни ящика, секунд
POLL_SECONDS = 30                  # как часто проверять новые письма
MAX_ACTIVE = 20                    # максимум одновременных ящиков
MAIL_CHANNEL_ID = int(os.environ.get("MAIL_CHANNEL_ID", "0") or 0)

PANEL_PREFIX = "📬 **Временная почта"
PANEL_TEXT = (
    "📬 **Временная почта на 7 дней**\n"
    "Нажми кнопку: бот создаст ящик с паролем. Письма и коды придут сюда сами.\n"
    f"-# Работает на {SERVICE}: https://{SERVICE}"
)

RE_ADDR = re.compile(r"Почта: `([^`]+)`")
RE_PASS = re.compile(r"Пароль: `([^`]+)`")
RE_EXP = re.compile(r"<t:(\d+):F>")

_client = None
_started = False
_channel_id = 0
_session = None
_active = {}   # адрес -> {"password", "expires", "channel_id", "message_id"}
_seen = {}     # адрес -> множество id уже показанных писем
_no_mentions = discord.AllowedMentions.none()


# ---------- вспомогательное ----------
def session():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession()
    return _session


def members(data):
    if isinstance(data, dict):
        return data.get("hydra:member") or data.get("member") or []
    return data or []


USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


async def api(method, path, token=None, **kw):
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with session().request(method, API + path, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=15), **kw) as r:
        if r.status == 204:
            return None
        raw = await r.text()
        try:
            data = json.loads(raw) if raw else None
        except Exception:
            data = None
        if r.status >= 400:
            detail = ""
            if isinstance(data, dict):
                detail = data.get("detail") or data.get("message") or ""
            if not detail:
                detail = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw or "")).strip()[:150]
            raise RuntimeError(f"{method} {path}: HTTP {r.status} {detail}".strip())
        return data


async def login(address, password):
    data = await api("POST", "/token", json={"address": address, "password": password})
    return data["token"]


def box_text(address, password, expires):
    return (
        f"📧 Почта: `{address}`\n"
        f"🔑 Пароль: `{password}`\n"
        f"⏳ Действует до: <t:{expires}:F> (<t:{expires}:R>)\n"
        f"-# Письма и коды появятся ниже сами. Работает на {SERVICE}: https://{SERVICE}"
    )


def parse_box(content):
    a, p, e = RE_ADDR.search(content or ""), RE_PASS.search(content or ""), RE_EXP.search(content or "")
    if a and p and e:
        return a.group(1), p.group(1), int(e.group(1))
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
    sender = detail.get("from") or {}
    name, addr = sender.get("name") or "", sender.get("address") or ""
    text = (detail.get("text") or "").strip()
    if not text:
        html_parts = detail.get("html") or []
        text = strip_html(" ".join(html_parts) if isinstance(html_parts, list) else str(html_parts))
    return {
        "sender": f"{name} <{addr}>".strip() if name else addr,
        "subject": detail.get("subject") or "",
        "text": text,
    }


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


# ---------- работа с ящиками ----------
async def create_mailbox():
    doms = [d["domain"] for d in members(await api("GET", "/domains"))
            if d.get("isActive", True) and not d.get("isPrivate", False)]
    if not doms:
        raise RuntimeError("нет доступных доменов")
    password = secrets.token_urlsafe(12)
    alphabet = string.ascii_lowercase + string.digits
    last = None
    for _ in range(4):
        address = "".join(secrets.choice(alphabet) for _ in range(10)) + "@" + random.choice(doms)
        try:
            await api("POST", "/accounts", json={"address": address, "password": password})
            return address, password
        except RuntimeError as e:
            last = e
    raise last


async def remove_account(address, password):
    try:
        token = await login(address, password)
        me = await api("GET", "/me", token=token)
        await api("DELETE", f"/accounts/{me['id']}", token=token)
    except Exception as e:
        print(f"⚠️ tempmail: не удалось удалить {address}: {e}")


async def expire_box(address, info):
    await remove_account(address, info["password"])
    _active.pop(address, None)
    _seen.pop(address, None)
    try:
        ch = _client.get_channel(info["channel_id"]) or await _client.fetch_channel(info["channel_id"])
        msg = await ch.fetch_message(info["message_id"])
        await msg.edit(content=f"⌛ Срок почты `{address}` вышел, ящик удалён.", view=None)
    except Exception:
        pass


async def post_new_mail(address, info, detail):
    ch = _client.get_channel(info["channel_id"]) or await _client.fetch_channel(info["channel_id"])
    ref = discord.MessageReference(message_id=info["message_id"], channel_id=info["channel_id"],
                                   fail_if_not_exists=False)
    await ch.send(content=f"📬 Новое письмо для `{address}`", embed=mail_embed(message_info(detail)),
                  reference=ref, allowed_mentions=_no_mentions)


async def poll_once():
    now = time.time()
    for address, info in list(_active.items()):
        if info["expires"] <= now:
            await expire_box(address, info)
            continue
        try:
            token = await login(address, info["password"])
            ids = [m["id"] for m in members(await api("GET", "/messages", token=token))]
            if address not in _seen:          # после перезапуска старые письма не пересылаем
                _seen[address] = set(ids)
                continue
            for mid in ids:
                if mid in _seen[address]:
                    continue
                _seen[address].add(mid)
                detail = await api("GET", f"/messages/{mid}", token=token)
                await post_new_mail(address, info, detail)
                await asyncio.sleep(0.3)
        except Exception as e:
            print(f"⚠️ tempmail: ошибка проверки {address}: {e}")
        await asyncio.sleep(0.3)             # лимит mail.tm: 8 запросов в секунду


async def poll_loop():
    while True:
        try:
            await poll_once()
        except Exception as e:
            print(f"⚠️ tempmail: ошибка цикла: {e}")
        await asyncio.sleep(POLL_SECONDS)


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
        try:
            address, password = await create_mailbox()
        except Exception as e:
            await interaction.followup.send(f"❌ Не удалось создать почту: `{e}`", ephemeral=True)
            return
        expires = int(time.time()) + LIFETIME
        msg = await interaction.channel.send(box_text(address, password, expires), view=MailBoxView(),
                                             suppress_embeds=True, allowed_mentions=_no_mentions)
        _active[address] = {"password": password, "expires": expires,
                            "channel_id": msg.channel.id, "message_id": msg.id}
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
        address, password, _ = box
        try:
            token = await login(address, password)
            ids = [m["id"] for m in members(await api("GET", "/messages", token=token))][:5]
            embeds = []
            for mid in ids:
                embeds.append(mail_embed(message_info(await api("GET", f"/messages/{mid}", token=token))))
        except Exception as e:
            await interaction.followup.send(f"❌ Не удалось проверить: `{e}`", ephemeral=True)
            return
        if not embeds:
            await interaction.followup.send("Писем пока нет.", ephemeral=True)
        else:
            await interaction.followup.send(f"Последние письма для `{address}`:", embeds=embeds, ephemeral=True)

    @discord.ui.button(label="Удалить почту", emoji="🗑️", style=discord.ButtonStyle.danger, custom_id="mail:delete")
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        box = parse_box(interaction.message.content)
        if not box:
            await interaction.followup.send("Эта почта уже удалена.", ephemeral=True)
            return
        address, password, _ = box
        await remove_account(address, password)
        _active.pop(address, None)
        _seen.pop(address, None)
        await interaction.message.edit(content=f"🗑️ Почта `{address}` удалена.", view=None)
        await interaction.followup.send("Готово, ящик удалён.", ephemeral=True)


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
            address, password, expires = box
            _active[address] = {"password": password, "expires": expires,
                                "channel_id": channel.id, "message_id": m.id}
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
