"""Roblox-логгер: для каждого аккаунта своя живая панель в канале (правится сама),
кнопки «Статистика» и «Друзья», полный журнал входов, выходов, игр и друзей.

Настройки (Render → Environment):
  USER_ID               ID аккаунтов Roblox через запятую
  ROBLOSECURITY         ключ запасного аккаунта (нужен, чтобы видеть КТО добавился/пропал из друзей)
  ROBLOX_CHANNEL_ID     ID канала с панелями
  ROBLOX_DATA_CHANNEL_ID  (по желанию) канал для файла с журналом; иначе тот же канал
  ROBLOX_INTERVAL       (по желанию) проверка статуса, секунды (по умолчанию 15)
  ROBLOX_FRIENDS_INTERVAL (по желанию) проверка друзей, секунды (по умолчанию 60)
  ROBLOX_TZ             (по желанию) часовой пояс для файла журнала (по умолчанию Europe/Samara)
  ROBLOX_FRIEND_CARDS   1 = дополнительно присылать отдельную карточку при новом/пропавшем друге
"""
import asyncio
import datetime
import io
import json
import os
import time

import aiohttp
import discord

INTERVAL = int(os.environ.get("ROBLOX_INTERVAL", "15") or 15)
FRIENDS_INTERVAL = int(os.environ.get("ROBLOX_FRIENDS_INTERVAL", "60") or 60)
AVATAR_REFRESH = 6 * 3600
MAX_FRIEND_ERRORS = 3
MAX_EVENTS = 1500          # сколько событий хранить на аккаунт
PANEL_EVENTS = 6           # сколько последних событий показывать в панели
SEND_FRIEND_CARDS = os.environ.get("ROBLOX_FRIEND_CARDS", "0") == "1"

GREEN, RED, BLUE, GRAY = 0x57F287, 0xED4245, 0x5865F2, 0x747F8D
NO_MENTIONS = discord.AllowedMentions.none()

CHANNEL_ID = int(os.environ.get("ROBLOX_CHANNEL_ID", "0") or 0)
DATA_CHANNEL_ID = int(os.environ.get("ROBLOX_DATA_CHANNEL_ID", "0") or 0)
USER_IDS = [int(x) for x in os.environ.get("USER_ID", "").split(",") if x.strip().isdigit()]
COOKIE = (os.environ.get("ROBLOSECURITY") or "").strip().strip('"').strip("'") or None

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("ROBLOX_TZ", "Europe/Samara"))
except Exception:
    TZ = datetime.timezone(datetime.timedelta(hours=4))

DATA_MARK = "🗂 Данные Roblox-логгера. Не удаляй это сообщение: тут хранится журнал."
DATA_NAME = "roblox-logger-data.json"

_client = None
_channel = None
_data_channel = None
_data_msg = None
_started = False
_csrf = {"token": None}
_last_err = {"text": None}
_save_lock = asyncio.Lock()
_dirty = False
_info = {}                 # uid -> (username, displayName)
AVATARS, BUSTS = {}, {}
_data = {"v": 1, "panels": {}, "acc": {}}


# ───────────────────────── запросы к Roblox ─────────────────────────

class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status} {body}"[:300])
        self.status = status


async def rget(url, data=None):
    """Запрос к Roblox (GET, либо POST с json). С ключом, если он задан."""
    global COOKIE
    for attempt in range(2):
        headers = {"User-Agent": "RobloxLogger/1.0"}
        if COOKIE:
            headers["Cookie"] = f".ROBLOSECURITY={COOKIE}"
            if _csrf["token"]:
                headers["x-csrf-token"] = _csrf["token"]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.request("POST" if data is not None else "GET", url, json=data, headers=headers) as r:
                if r.status == 200:
                    return await r.json(content_type=None)
                body = (await r.text())[:200].replace("\n", " ")
                token = r.headers.get("x-csrf-token")
                if r.status == 403 and token and attempt == 0:
                    _csrf["token"] = token
                    continue
                if r.status == 401 and COOKIE:
                    print("ROBLOSECURITY недействителен. Работаю без входа.", flush=True)
                    COOKIE = None
                    await notify_cookie_lost()
                    continue
                raise HttpError(r.status, body)


async def notify_cookie_lost():
    try:
        await _channel.send(embed=discord.Embed(
            title="⚠️ Ключ запасного аккаунта не работает",
            description="Бот продолжает работать без входа: статусы приходят, "
                        "но кто именно добавился или пропал из друзей, он узнать не сможет.\n\n"
                        "Получи новый ключ, замени `ROBLOSECURITY` в Render → Environment и перезапусти бота.",
            color=0xFEE75C), allowed_mentions=NO_MENTIONS)
    except Exception as e:
        print("roblox: не удалось отправить предупреждение:", e, flush=True)


async def report_error(text):
    print("roblox: ошибка, повторю позже:", text, flush=True)
    if text == _last_err["text"]:
        return
    _last_err["text"] = text
    try:
        await _channel.send(f"⚠️ Roblox не отдаёт статус: `{text[:300]}`\nПовторяю каждые {INTERVAL} с.",
                            allowed_mentions=NO_MENTIONS)
    except Exception:
        pass


async def load_avatars():
    ids = ",".join(str(i) for i in USER_IDS)
    for kind, storage in (("avatar-headshot", AVATARS), ("avatar-bust", BUSTS)):
        try:
            data = (await rget(f"https://thumbnails.roblox.com/v1/users/{kind}"
                               f"?userIds={ids}&size=150x150&format=Png&isCircular=false"))["data"]
            for it in data:
                if it.get("imageUrl"):
                    storage[it["targetId"]] = it["imageUrl"]
        except Exception as e:
            print(f"roblox: аватарки ({kind}) не загружены: {e}", flush=True)


async def get_user(uid):
    try:
        u = await rget(f"https://users.roblox.com/v1/users/{uid}")
        return (u.get("name") or "", u.get("displayName") or "")
    except Exception:
        return ("", "")


async def find_game_name(p):
    if p.get("lastLocation"):
        return p["lastLocation"]
    try:
        uni = p.get("universeId")
        place = p.get("rootPlaceId") or p.get("placeId")
        if not uni and place:
            uni = (await rget(f"https://apis.roblox.com/universes/v1/places/{place}/universe")).get("universeId")
        if uni:
            return (await rget(f"https://games.roblox.com/v1/games?universeIds={uni}"))["data"][0]["name"]
    except Exception as e:
        print("roblox: название игры не узнал:", e, flush=True)
    return None


async def fetch_friends(uid):
    """{id(str): ник} или None, если список недоступен."""
    if not COOKIE:
        return None
    try:
        data = (await rget(f"https://friends.roblox.com/v1/users/{uid}/friends"))["data"]
        return {str(f["id"]): f["name"] for f in data}
    except Exception as e:
        print(f"roblox: список друзей {uid} не получен: {e}", flush=True)
        return None


async def get_users(ids):
    if not ids:
        return {}
    try:
        data = (await rget("https://users.roblox.com/v1/users",
                           {"userIds": list(ids), "excludeBannedUsers": False}))["data"]
        return {u["id"]: (u.get("name") or "", u.get("displayName") or "") for u in data}
    except Exception as e:
        print("roblox: имена друзей не получены:", e, flush=True)
        return {}


async def get_heads(ids):
    if not ids:
        return {}
    try:
        data = (await rget("https://thumbnails.roblox.com/v1/users/avatar-headshot"
                           f"?userIds={','.join(str(i) for i in ids)}&size=150x150&format=Png&isCircular=false"))["data"]
        return {it["targetId"]: it["imageUrl"] for it in data if it.get("imageUrl")}
    except Exception as e:
        print("roblox: аватарки друзей не получены:", e, flush=True)
        return {}


# ───────────────────────── данные и журнал ─────────────────────────

def new_acc():
    return {"events": [], "last": None, "friends": None, "count": None, "ferrors": 0, "fdisabled": False,
            "cur": dict.fromkeys(("online_since", "game_since", "game_id", "game_name", "game_place"))}


def acc(uid):
    key = str(uid)
    a = _data["acc"].setdefault(key, new_acc())
    for k, v in new_acc().items():
        a.setdefault(k, v)
    return a


def add_event(a, kind, **kw):
    global _dirty
    e = {"t": int(time.time()), "k": kind}
    e.update(kw)
    a["events"].append(e)
    if len(a["events"]) > MAX_EVENTS:
        del a["events"][:len(a["events"]) - MAX_EVENTS]
    _dirty = True


def dur_text(sec):
    sec = max(0, int(sec))
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, s = divmod(sec, 60)
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин {s} сек"
    return f"{s} сек"


def label_of(uid):
    un, dn = _info.get(uid, ("", ""))
    if un and dn and dn != un:
        return f"{dn} (@{un})"
    return un or dn or str(uid)


def game_link(name, place_id):
    if not place_id:
        return name
    safe = name.replace("[", "\\[").replace("]", "\\]")
    return f"[{safe}](https://www.roblox.com/games/{place_id})"


def event_line(e):
    """Строка для Discord (время подстраивается под часовой пояс зрителя)."""
    t = f"<t:{int(e['t'])}:t>"
    k = e["k"]
    if k == "on":
        return f"🔵 {t} зашёл в Roblox"
    if k == "off":
        return f"⚫ {t} вышел из Roblox · был в сети {dur_text(e.get('dur', 0))}"
    if k == "join":
        return f"🟢 {t} зашёл в игру «{e.get('g', '?')}»"
    if k == "leave":
        return f"🔴 {t} вышел из игры «{e.get('g', '?')}» · был {dur_text(e.get('dur', 0))}"
    if k == "fadd":
        return f"➕ {t} друг **{e.get('n', '?')}** (@{e.get('u', '')})"
    if k == "fdel":
        return f"➖ {t} пропал из друзей **{e.get('n', '?')}** (@{e.get('u', '')})"
    if k == "fcnt":
        return f"👥 {t} друзей {e.get('fa')} → {e.get('fb')} (кто именно, неизвестно: нет ключа)"
    return f"{t} {k}"


def event_plain(e):
    """Строка для текстового файла журнала."""
    ts = datetime.datetime.fromtimestamp(e["t"], TZ).strftime("%Y-%m-%d %H:%M:%S")
    k = e["k"]
    if k == "on":
        s = "зашёл в Roblox"
    elif k == "off":
        s = f"вышел из Roblox (был в сети {dur_text(e.get('dur', 0))})"
    elif k == "join":
        s = f"зашёл в игру: {e.get('g', '?')}"
    elif k == "leave":
        s = f"вышел из игры: {e.get('g', '?')} (был {dur_text(e.get('dur', 0))})"
    elif k == "fadd":
        s = f"новый друг: {e.get('n', '?')} (@{e.get('u', '')}) https://www.roblox.com/users/{e.get('id')}/profile"
    elif k == "fdel":
        s = f"пропал из друзей: {e.get('n', '?')} (@{e.get('u', '')}) https://www.roblox.com/users/{e.get('id')}/profile"
    elif k == "fcnt":
        s = f"друзей {e.get('fa')} -> {e.get('fb')}"
    else:
        s = k
    return f"{ts}  {s}"


def status_of(a):
    cur = a["cur"]
    if cur["game_since"]:
        return "game"
    if cur["online_since"]:
        return "on"
    return "off"


def compute_stats(a, window):
    now = time.time()
    lo = now - window if window else 0
    online = game = joins = 0
    games = {}
    for e in a["events"]:
        if e["t"] < lo:
            continue
        if e["k"] == "off":
            online += e.get("dur", 0)
        elif e["k"] == "leave":
            d = e.get("dur", 0)
            game += d
            games[e.get("g", "?")] = games.get(e.get("g", "?"), 0) + d
        elif e["k"] == "join":
            joins += 1
    cur = a["cur"]
    if cur["online_since"]:
        online += now - max(cur["online_since"], lo)
    if cur["game_since"]:
        d = now - max(cur["game_since"], lo)
        game += d
        name = cur["game_name"] or "?"
        games[name] = games.get(name, 0) + d
    return online, game, joins, games


# ───────────────────────── хранение в Discord ─────────────────────────

def _payload():
    return json.dumps(_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def save():
    """Сохраняет журнал вложением в служебное сообщение (диск Render стирается при перезапуске)."""
    global _data_msg, _dirty
    async with _save_lock:
        _dirty = False
        try:
            f = discord.File(io.BytesIO(_payload()), filename=DATA_NAME)
            if _data_msg is not None:
                try:
                    await _data_msg.edit(attachments=[f])
                    return
                except discord.NotFound:
                    _data_msg = None
                    f = discord.File(io.BytesIO(_payload()), filename=DATA_NAME)
            _data_msg = await _data_channel.send(DATA_MARK, file=f, allowed_mentions=NO_MENTIONS)
            try:
                await _data_msg.pin()
            except Exception:
                pass
        except Exception as e:
            _dirty = True
            print("roblox: не удалось сохранить журнал:", e, flush=True)


async def _find_data_message(ch):
    cands = []
    try:
        r = ch.pins()
        cands += [m async for m in r] if hasattr(r, "__aiter__") else list(await r)
    except Exception as e:
        print("roblox: закреплённые не прочитал:", e, flush=True)
    try:
        async for m in ch.history(limit=300):
            cands.append(m)
    except Exception as e:
        print("roblox: историю не прочитал:", e, flush=True)
    for m in cands:
        if _client.user and m.author.id == _client.user.id and m.content.startswith("🗂 Данные Roblox"):
            for att in m.attachments:
                if att.filename == DATA_NAME:
                    return m, att
    return None, None


async def load_data():
    global _data, _data_msg
    m, att = await _find_data_message(_data_channel)
    if not m:
        print("roblox: файл журнала не найден, начинаю с нуля", flush=True)
        return
    try:
        raw = await att.read()
        d = json.loads(raw.decode("utf-8"))
        if isinstance(d, dict) and "acc" in d:
            d.setdefault("panels", {})
            _data = d
            _data_msg = m
            print(f"roblox: журнал загружен, аккаунтов: {len(d['acc'])}", flush=True)
    except Exception as e:
        print("roblox: журнал повреждён, начинаю с нуля:", e, flush=True)


# ───────────────────────── панели ─────────────────────────

def panel_embed(uid):
    a = acc(uid)
    cur = a["cur"]
    st = status_of(a)
    lines = []
    if st == "game":
        color = GREEN
        lines.append(f"🟢 **В игре:** {game_link(cur['game_name'] or 'название скрыто', cur['game_place'])}")
        lines.append(f"Играет <t:{int(cur['game_since'])}:R>")
        if cur["online_since"]:
            lines.append(f"В сети <t:{int(cur['online_since'])}:R>")
    elif st == "on":
        color = BLUE
        lines.append("🔵 **В сети**")
        lines.append(f"Зашёл <t:{int(cur['online_since'])}:R>")
    else:
        color = GRAY
        lines.append("⚫ **Не в сети**")
        lines.append(f"Был в сети <t:{int(a['last'])}:R>" if a.get("last") else "Пока нет данных")
    n = len(a["friends"]) if a.get("friends") is not None else a.get("count")
    if n is not None:
        lines.append(f"👥 Друзей: **{n}**")
    e = discord.Embed(description="\n".join(lines), color=color,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_author(name=label_of(uid), url=f"https://www.roblox.com/users/{uid}/profile",
                 icon_url=AVATARS.get(uid))
    if BUSTS.get(uid):
        e.set_thumbnail(url=BUSTS[uid])
    recent = [event_line(x) for x in reversed(a["events"][-PANEL_EVENTS:])]
    e.add_field(name="Последние события", value=("\n".join(recent) or "—")[:1000], inline=False)
    e.set_footer(text="Обновлено")
    return e


class CopyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:(?P<k>[nu]):(?P<t>.+)"):
    """Кнопка «Ник» / «Юзер» на карточке друга: бот присылает текст только тебе."""

    def __init__(self, kind, text):
        self.kind, self.text = kind, text
        super().__init__(discord.ui.Button(
            label="Ник" if kind == "n" else "Юзер", emoji="📋",
            style=discord.ButtonStyle.secondary, custom_id=f"rb:{kind}:{text}"[:100]))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["k"], match["t"])

    async def callback(self, interaction):
        await interaction.response.send_message(self.text, ephemeral=True)


class PanelButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb2:(?P<a>[sf]):(?P<u>\d+)"):
    """Кнопки под панелью: «Статистика» и «Друзья»."""

    def __init__(self, action, uid):
        self.action, self.uid = action, uid
        super().__init__(discord.ui.Button(
            label="Статистика" if action == "s" else "Друзья",
            emoji="📊" if action == "s" else "👥",
            style=discord.ButtonStyle.secondary, custom_id=f"rb2:{action}:{uid}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["a"], int(match["u"]))

    async def callback(self, interaction):
        try:
            if self.action == "s":
                await show_stats(interaction, self.uid)
            else:
                await show_friends(interaction, self.uid)
        except Exception as e:
            print("roblox: ошибка кнопки:", e, flush=True)
            try:
                await interaction.response.send_message(f"⚠️ Не получилось: `{e}`", ephemeral=True)
            except Exception:
                pass


def panel_view(uid):
    v = discord.ui.View(timeout=None)
    v.add_item(PanelButton("s", uid))
    v.add_item(PanelButton("f", uid))
    v.add_item(discord.ui.Button(label="Профиль", emoji="🔗", style=discord.ButtonStyle.link,
                                 url=f"https://www.roblox.com/users/{uid}/profile"))
    return v


async def refresh_panel(uid):
    global _dirty
    key = str(uid)
    mid = _data["panels"].get(key)
    embed, view = panel_embed(uid), panel_view(uid)
    try:
        if mid:
            try:
                await _channel.get_partial_message(int(mid)).edit(embed=embed, view=view)
                return
            except discord.NotFound:
                pass
        m = await _channel.send(embed=embed, view=view, allowed_mentions=NO_MENTIONS)
        _data["panels"][key] = m.id
        _dirty = True
    except Exception as e:
        print(f"roblox: панель {uid} не обновлена: {e}", flush=True)


# ───────────────────────── статистика и друзья (по кнопкам) ─────────────────────────

def stats_embed(uid):
    a = acc(uid)
    e = discord.Embed(title=f"📊 Статистика: {label_of(uid)}", color=BLUE)
    for title, window in (("За 24 часа", 86400), ("За 7 дней", 7 * 86400), ("За всё время", None)):
        on, game, joins, games = compute_stats(a, window)
        txt = f"В сети: **{dur_text(on)}**\nВ играх: **{dur_text(game)}**\nЗаходов в игры: **{joins}**"
        if window == 7 * 86400 and games:
            top = sorted(games.items(), key=lambda x: -x[1])[:3]
            txt += "\nТоп игр: " + ", ".join(f"{g} ({dur_text(d)})" for g, d in top)
        e.add_field(name=title, value=txt[:1000], inline=False)
    recent = [event_line(x) for x in reversed(a["events"][-10:])]
    e.add_field(name="Последние события", value=("\n".join(recent) or "—")[:1000], inline=False)
    e.set_footer(text="Время по событиям, примерно. Весь журнал в кнопке ниже.")
    return e


class LogButton(discord.ui.Button):
    def __init__(self, uid):
        super().__init__(label="Весь журнал (.txt)", emoji="📄", style=discord.ButtonStyle.primary)
        self.uid = uid

    async def callback(self, interaction):
        a = acc(self.uid)
        head = f"Журнал: {label_of(self.uid)}\nСобытий: {len(a['events'])}\n\n"
        text = head + "\n".join(event_plain(x) for x in a["events"]) + "\n"
        name = (_info.get(self.uid, ("", ""))[0] or str(self.uid)) + "_log.txt"
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(text.encode("utf-8")), filename=name), ephemeral=True)


async def show_stats(interaction, uid):
    v = discord.ui.View(timeout=600)
    v.add_item(LogButton(uid))
    await interaction.response.send_message(embed=stats_embed(uid), view=v, ephemeral=True)


async def show_friends(interaction, uid):
    a = acc(uid)
    items = [e for e in a["events"] if e["k"] in ("fadd", "fdel", "fcnt")][-15:]
    n = len(a["friends"]) if a.get("friends") is not None else a.get("count")
    head = f"👥 Друзья: {label_of(uid)}" + (f" · сейчас {n}" if n is not None else "")
    if not items:
        body = "Изменений в друзьях пока не было."
    else:
        out = []
        for e in reversed(items):
            ts = datetime.datetime.fromtimestamp(e["t"], TZ).strftime("%d.%m %H:%M")
            if e["k"] == "fcnt":
                out.append(f"👥 {ts}: {e.get('fa')} → {e.get('fb')} (кто, неизвестно)")
                continue
            sign = "➕" if e["k"] == "fadd" else "➖"
            out.append(f"{sign} {ts}: {e.get('n')} (@{e.get('u')})\nhttps://www.roblox.com/users/{e.get('id')}/profile")
        body = "\n\n".join(out)
    await interaction.response.send_message((head + "\n\n" + body)[:1900], ephemeral=True,
                                            suppress_embeds=True)


# ───────────────────────── проверки ─────────────────────────

async def check(p, uid):
    """Сравнивает статус с сохранённым, пишет события. Возвращает True, если что-то изменилось."""
    a = acc(uid)
    cur = a["cur"]
    status = p["userPresenceType"]  # 0 офлайн, 1 в сети, 2 в игре, 3 Studio
    in_game = status == 2
    new_id = p.get("universeId")
    new_place = p.get("rootPlaceId") or p.get("placeId")
    joining = in_game and (cur["game_since"] is None or new_id != cur["game_id"])
    new_name = ((await find_game_name(p)) or "название скрыто") if joining else cur["game_name"]
    if not in_game:
        new_name = None

    went_online = status != 0 and cur["online_since"] is None
    left_game = cur["game_since"] is not None and (not in_game or new_id != cur["game_id"])
    joined_game = in_game and (cur["game_since"] is None or left_game)
    went_offline = status == 0 and cur["online_since"] is not None
    now = time.time()
    changed = went_online or left_game or joined_game or went_offline

    if went_online:
        add_event(a, "on")
    if left_game:
        add_event(a, "leave", g=cur["game_name"] or "?", p=cur["game_place"], dur=int(now - cur["game_since"]))
    if joined_game:
        add_event(a, "join", g=new_name, p=new_place)
    if went_offline:
        add_event(a, "off", dur=int(now - cur["online_since"]))
        a["last"] = int(now)

    if went_online:
        cur["online_since"] = now
    if joined_game:
        cur["game_since"], cur["game_id"] = now, new_id
        cur["game_name"], cur["game_place"] = new_name, new_place
    elif left_game:
        cur["game_since"] = cur["game_id"] = cur["game_name"] = cur["game_place"] = None
    if went_offline:
        cur["online_since"] = None
    return changed


async def send_friend_card(owner_uid, friend_id, added, nick, username, head):
    url = f"https://www.roblox.com/users/{friend_id}/profile"
    lines = [f"**Ник:** {nick}"]
    if username:
        lines.append(f"**Юзер:** @{username}")
    lines += ["", "➕ **Появился в друзьях**" if added else "➖ **Пропал из друзей**"]
    e = discord.Embed(description="\n".join(lines), color=GREEN if added else RED,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_author(name=nick, url=url, icon_url=head)
    if BUSTS.get(owner_uid):
        e.set_thumbnail(url=BUSTS[owner_uid])
    v = discord.ui.View(timeout=None)
    v.add_item(CopyButton("n", nick))
    if username:
        v.add_item(CopyButton("u", username))
    v.add_item(discord.ui.Button(label="Профиль", emoji="🔗", style=discord.ButtonStyle.link, url=url))
    await _channel.send(embed=e, view=v, allowed_mentions=NO_MENTIONS)


async def check_friends(uid):
    """Возвращает True, если список или число друзей изменились."""
    global _dirty
    a = acc(uid)
    if a["fdisabled"]:
        return False
    friends = await fetch_friends(uid)
    if friends is None:
        if COOKIE:
            return False            # временный сбой, попробуем в следующий раз
        try:
            count = (await rget(f"https://friends.roblox.com/v1/users/{uid}/friends/count"))["count"]
        except Exception as e:
            a["ferrors"] += 1
            print(f"roblox: число друзей {uid} не получено: {e}", flush=True)
            if a["ferrors"] >= MAX_FRIEND_ERRORS:
                a["fdisabled"] = True
            return False
        a["ferrors"] = 0
        if a.get("count") is not None and count != a["count"]:
            add_event(a, "fcnt", fa=a["count"], fb=count)
            a["count"] = count
            return True
        if a.get("count") is None:
            a["count"] = count
            _dirty = True
            return True
        return False

    a["ferrors"] = 0
    old = a.get("friends")
    if old is not None:
        added = sorted(friends.keys() - old.keys())
        removed = sorted(old.keys() - friends.keys())
        changed = added + removed
        if changed:
            infos = await get_users([int(x) for x in changed])
            heads = await get_heads([int(x) for x in changed]) if SEND_FRIEND_CARDS else {}
            for fid in changed:
                info = infos.get(int(fid))
                username = (info[0] if info and info[0] else (friends.get(fid) or old.get(fid) or ""))
                nick = (info[1] if info and info[1] else "") or username or f"id {fid}"
                is_add = fid in added
                add_event(a, "fadd" if is_add else "fdel", id=fid, n=nick, u=username)
                if SEND_FRIEND_CARDS:
                    try:
                        await send_friend_card(uid, fid, is_add, nick, username, heads.get(int(fid)))
                    except Exception as e:
                        print("roblox: карточка друга не отправлена:", e, flush=True)
    changed_any = friends != old or a.get("count") != len(friends)
    a["friends"] = friends
    a["count"] = len(friends)
    if changed_any:
        _dirty = True
    return changed_any


async def watch():
    try:
        if COOKIE:
            me = await rget("https://users.roblox.com/v1/users/authenticated")
            print(f"roblox: вход по ROBLOSECURITY как {me.get('name')} (id {me.get('id')})", flush=True)
    except Exception as e:
        print(f"roblox: ключ не принят: {e}", flush=True)

    await load_data()
    await load_avatars()
    for uid in USER_IDS:
        _info[uid] = await get_user(uid)
        acc(uid)
    for uid in USER_IDS:
        await refresh_panel(uid)
    await save()

    last_avatars = time.time()
    last_friends = 0
    while True:
        refresh = set()
        try:
            res = await rget("https://presence.roblox.com/v1/presence/users", {"userIds": USER_IDS})
            for p in res["userPresences"]:
                if await check(p, p["userId"]):
                    refresh.add(p["userId"])
            _last_err["text"] = None
        except Exception as e:
            await report_error(str(e))

        if time.time() - last_avatars >= AVATAR_REFRESH:
            last_avatars = time.time()
            await load_avatars()
            refresh.update(USER_IDS)

        if time.time() - last_friends >= FRIENDS_INTERVAL:
            last_friends = time.time()
            for uid in USER_IDS:
                try:
                    if await check_friends(uid):
                        refresh.add(uid)
                except Exception as e:
                    print("roblox: ошибка проверки друзей:", e, flush=True)

        for uid in refresh:
            await refresh_panel(uid)
        if _dirty:
            await save()
        await asyncio.sleep(INTERVAL)


def find_channel():
    if CHANNEL_ID:
        return _client.get_channel(CHANNEL_ID)
    for g in _client.guilds:
        for ch in g.text_channels:
            n = ch.name.lower()
            if "роблокс" in n or "roblox" in n or "логгер" in n or "logger" in n:
                return ch
    return None


async def setup(client):
    global _client, _channel, _data_channel, _started
    if _started:
        return
    _client = client
    _channel = find_channel()
    if _channel is None:
        print("⚠️ roblox: канал не найден (проверь ROBLOX_CHANNEL_ID и права бота)", flush=True)
        return
    _data_channel = (client.get_channel(DATA_CHANNEL_ID) if DATA_CHANNEL_ID else None) or _channel
    if not USER_IDS:
        print("⚠️ roblox: не задана переменная USER_ID", flush=True)
        try:
            await _channel.send("⚠️ Roblox-логгер не запущен: в Render → Environment нет переменной `USER_ID` "
                                "(ID аккаунтов Roblox через запятую).", allowed_mentions=NO_MENTIONS)
        except Exception as e:
            print("roblox: не удалось написать в канал:", e, flush=True)
        return
    _started = True
    try:
        client.add_dynamic_items(CopyButton, PanelButton)
    except Exception as e:
        print("roblox: кнопки не подключены:", e, flush=True)
    asyncio.create_task(_run())
    print(f"🎮 roblox запущен в канале #{_channel.name}, аккаунтов: {len(USER_IDS)}", flush=True)


async def _run():
    while True:
        try:
            await watch()
        except Exception as e:
            print("roblox: сбой, перезапуск через 60 с:", e, flush=True)
            await asyncio.sleep(60)
