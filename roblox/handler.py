"""Roblox-логгер внутри бота: следит за аккаунтами и пишет карточки в канал «Роблокс логгер».

Настройки (Render → Environment):
  USER_ID          ID аккаунтов Roblox через запятую
  ROBLOSECURITY    ключ запасного аккаунта (по желанию, нужен для списка друзей с никами)
  ROBLOX_CHANNEL_ID  ID канала (по желанию; иначе бот ищет канал со словом «роблокс» / «roblox» / «логгер»)
  ROBLOX_PROXY     адрес прокси, например http://user:pass@host:port (по желанию; если Roblox
                   не отвечает с IP Render)
  ROBLOX_IPV6      поставь 1, чтобы разрешить IPv6 (по умолчанию только IPv4)
"""
import asyncio
import datetime
import json
import os
import socket
import time
from email.utils import parsedate_to_datetime

import aiohttp
import discord

INTERVAL = 60            # базовый интервал проверки статуса, секунды
FRIENDS_INTERVAL = 300   # секунды между проверками друзей
REQUEST_TIMEOUT = 25
CONNECT_TIMEOUT = 8      # на подключение: если не вышло быстро, лучше повторить
PRESENCE_RETRIES = 3     # быстрых повторов при таймауте/обрыве, прежде чем считать цикл неудачным
RATE_LIMIT_FALLBACK = 60  # пауза, если Roblox не прислал Retry-After
AVATAR_REFRESH = 6 * 3600
MAX_FRIEND_ERRORS = 3

GREEN, RED, BLUE, GRAY = 0x57F287, 0xED4245, 0x5865F2, 0x747F8D
NO_MENTIONS = discord.AllowedMentions.none()

CHANNEL_ID = int(os.environ.get("ROBLOX_CHANNEL_ID", "0") or 0)
USER_IDS = [int(x) for x in os.environ.get("USER_ID", "").split(",") if x.strip().isdigit()]
PROXY = (os.environ.get("ROBLOX_PROXY") or "").strip() or None
ALLOW_IPV6 = os.environ.get("ROBLOX_IPV6", "").strip() in ("1", "true", "yes")
COOKIE = (os.environ.get("ROBLOSECURITY") or "").strip().strip('"').strip("'") or None

_client = None
_channel = None
_started = False
_csrf = {"token": None}
AVATARS, BUSTS = {}, {}
_last_err = {"text": None}
_session = None
_request_lock = asyncio.Lock()
_rate_limited_until = 0.0
_friends_task = None


class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status} {body}"[:300])
        self.status = status


async def _get_session():
    """Одна общая HTTP-сессия вместо новой сессии на каждый запрос."""
    global _session
    if _session is None or _session.closed:
        timeout = _make_timeout(REQUEST_TIMEOUT)
        # Только IPv4: на хостингах зависший IPv6-маршрут даёт именно такие «немые» таймауты.
        connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300,
                                         family=0 if ALLOW_IPV6 else socket.AF_INET)
        _session = aiohttp.ClientSession(timeout=timeout, connector=connector)
    return _session


def _make_timeout(total):
    """Раздельные таймауты: по названию ошибки в логе видно, где завис запрос."""
    return aiohttp.ClientTimeout(total=total, connect=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT,
                                 sock_read=total)


def _retry_after_seconds(value):
    """Понимает Retry-After как число секунд или HTTP-date."""
    if not value:
        return RATE_LIMIT_FALLBACK
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return max(1.0, (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
        except Exception:
            return RATE_LIMIT_FALLBACK


async def rget(url, data=None, timeout=None):
    """Запрос к Roblox. При HTTP 429 включает общую паузу для всех запросов."""
    global COOKIE, _rate_limited_until
    async with _request_lock:
        wait = _rate_limited_until - time.monotonic()
        if wait > 0:
            print(f"roblox: действует ограничение запросов, жду {int(wait) + 1} с.", flush=True)
            await asyncio.sleep(wait)

        for attempt in range(2):
            headers = {"User-Agent": "RobloxLogger/1.0"}
            if COOKIE:
                headers["Cookie"] = f".ROBLOSECURITY={COOKIE}"
                if _csrf["token"]:
                    headers["x-csrf-token"] = _csrf["token"]
            session = await _get_session()
            extra = {"timeout": _make_timeout(timeout)} if timeout else {}
            if PROXY:
                extra["proxy"] = PROXY
            async with session.request("POST" if data is not None else "GET", url,
                                       json=data, headers=headers, **extra) as r:
                if r.status == 200:
                    return await r.json(content_type=None)

                body = (await r.text())[:200].replace("\n", " ")
                token = r.headers.get("x-csrf-token")
                if r.status == 403 and token and attempt == 0:
                    _csrf["token"] = token
                    continue

                if r.status == 429:
                    delay = _retry_after_seconds(r.headers.get("Retry-After"))
                    _rate_limited_until = max(_rate_limited_until, time.monotonic() + delay)
                    print(f"roblox: HTTP 429; следующий запрос не раньше чем через {int(delay)} с.", flush=True)
                    raise HttpError(429, f"rate limited; пауза {int(delay)} с. {body}")

                if r.status == 401 and COOKIE:
                    COOKIE = None
                    print("ROBLOSECURITY недействителен (HTTP 401). Продолжаю без входа.", flush=True)
                    await notify_cookie_lost()
                    continue
                raise HttpError(r.status, body)


async def rget_retry(url, data=None, timeout=None, tries=PRESENCE_RETRIES):
    """rget + несколько быстрых повторов при таймауте/обрыве соединения (но не при HTTP-ошибках)."""
    for i in range(tries):
        try:
            return await rget(url, data, timeout)
        except (asyncio.TimeoutError, aiohttp.ClientConnectionError) as e:
            if i == tries - 1:
                raise
            print(f"roblox: {err_text(e)} при запросе {url.split('?')[0]}, быстрый повтор {i + 2}/{tries}", flush=True)
            await asyncio.sleep(2 + 3 * i)


async def notify_cookie_lost():
    if _channel is None:
        return
    try:
        await _channel.send(embed=discord.Embed(
            title="⚠️ Ключ запасного аккаунта не работает",
            description="Бот продолжает работать без входа: входы и выходы приходят, "
                        "но список друзей с никами может пропасть.\n\n"
                        "Получи новый ключ, замени `ROBLOSECURITY` в Render → Environment и перезапусти бота.",
            color=0xFEE75C), allowed_mentions=NO_MENTIONS)
    except Exception as e:
        print("roblox: не удалось отправить предупреждение:", e, flush=True)


def err_text(e):
    """Текст ошибки; у таймаута он пустой, поэтому добавляем название."""
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


def duration(start):
    sec = int(time.time() - start)
    h, sec = divmod(sec, 3600)
    m, sec = divmod(sec, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин {sec} сек"


def game_link(name, place_id):
    if not place_id:
        return name
    safe = name.replace("[", "\\[").replace("]", "\\]")
    return f"[{safe}](https://www.roblox.com/games/{place_id})"


def card(name, user_id, lines, color, fields=None):
    e = discord.Embed(description="\n".join(lines), color=color,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_author(name=name, url=f"https://www.roblox.com/users/{user_id}/profile",
                 icon_url=AVATARS.get(user_id))
    if BUSTS.get(user_id):
        e.set_thumbnail(url=BUSTS[user_id])
    for n, v in (fields or []):
        e.add_field(name=n, value=v, inline=False)
    return e


async def send(name, user_id, lines, color, fields=None):
    await _channel.send(embed=card(name, user_id, lines, color, fields), allowed_mentions=NO_MENTIONS)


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


async def get_name(user_id):
    try:
        u = await rget(f"https://users.roblox.com/v1/users/{user_id}")
        if u.get("displayName") and u["displayName"] != u["name"]:
            return f"{u['displayName']} (@{u['name']})"
        return u["name"]
    except Exception:
        return str(user_id)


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


async def check(p, st, name):
    status = p["userPresenceType"]  # 0 офлайн, 1 в сети, 2 в игре, 3 Studio
    in_game = status == 2
    new_id = p.get("universeId")
    new_place = p.get("rootPlaceId") or p.get("placeId")
    joining = in_game and (st["game_since"] is None or new_id != st["game_id"])
    new_name = ((await find_game_name(p)) or "название скрыто") if joining else st["game_name"]
    if not in_game:
        new_name = None

    went_online = status != 0 and st["online_since"] is None
    left_game = st["game_since"] is not None and (not in_game or new_id != st["game_id"])
    joined_game = in_game and (st["game_since"] is None or left_game)
    went_offline = status == 0 and st["online_since"] is not None

    uid = p["userId"]
    if went_online:
        await send(name, uid, ["🔵 Зашёл в Roblox"], BLUE)
    if left_game:
        await send(name, uid, [f"🔴 Вышел из игры. Был в игре: {duration(st['game_since'])}"], RED,
                   [("Игра", game_link(st["game_name"], st["game_place"]))])
    if joined_game:
        await send(name, uid, ["🟢 Зашёл в игру"], GREEN, [("Игра", game_link(new_name, new_place))])
    if went_offline:
        await send(name, uid, [f"⚫ Вышел из Roblox. Был в сети: {duration(st['online_since'])}"], GRAY)

    if went_online:
        st["online_since"] = time.time()
    if joined_game:
        st["game_since"], st["game_id"] = time.time(), new_id
        st["game_name"], st["game_place"] = new_name, new_place
    elif left_game:
        st["game_since"] = st["game_id"] = st["game_name"] = st["game_place"] = None
    if went_offline:
        st["online_since"] = None


_hidden = set()   # аккаунты, у которых список друзей закрыт


async def fetch_friends(user_id, name):
    if not COOKIE or user_id in _hidden:
        return None
    try:
        data = (await rget(f"https://friends.roblox.com/v1/users/{user_id}/friends", timeout=30))["data"]
        return {f["id"]: f["name"] for f in data}
    except HttpError as e:
        if e.status in (400, 403, 404):
            _hidden.add(user_id)
            print(f"roblox: у {name} список друзей закрыт, слежу только за числом друзей", flush=True)
        elif e.status != 429:
            print(f"roblox: список друзей {name} не получен: {err_text(e)}", flush=True)
        return None
    except Exception as e:
        print(f"roblox: список друзей {name} не получен: {err_text(e)}", flush=True)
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


class CopyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"rb:(?P<k>[nu]):(?P<t>.+)"):
    """Кнопка «Ник» / «Юзер»: по нажатию бот присылает текст только тебе (его легко скопировать).
    Текст хранится в самой кнопке, поэтому работает и после перезапуска бота."""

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


def friend_view(nick, username, url):
    """Кнопки под карточкой: скопировать ник, скопировать юзернейм, открыть профиль."""
    v = discord.ui.View(timeout=None)
    if nick:
        v.add_item(CopyButton("n", nick))
    if username:
        v.add_item(CopyButton("u", username))
    v.add_item(discord.ui.Button(label="Профиль", emoji="🔗", style=discord.ButtonStyle.link, url=url))
    return v


async def send_friend_card(owner, owner_id, friend_id, added, info, head):
    username, display = info or ("", "")
    nick = display or username or f"id {friend_id}"
    url = f"https://www.roblox.com/users/{friend_id}/profile"
    lines = [f"**Ник:** {nick}"]
    if username:
        lines.append(f"**Юзер:** @{username}")
    lines += ["", "➕ **Появился в друзьях**" if added else "➖ **Пропал из друзей**"]
    e = discord.Embed(description="\n".join(lines), color=GREEN if added else RED,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_author(name=nick, url=url, icon_url=head)
    if BUSTS.get(owner_id):
        e.set_thumbnail(url=BUSTS[owner_id])
    await _channel.send(embed=e, view=friend_view(nick, username, url), allowed_mentions=NO_MENTIONS)


async def check_friends(user_id, name, st):
    if time.time() < st.get("pause_until", 0):
        return
    if _rate_limited_until > time.monotonic():
        return                      # Roblox просил подождать: друзей пропускаем
    friends = await fetch_friends(user_id, name)
    count = len(friends) if friends is not None else None
    if count is None:
        try:
            count = (await rget(f"https://friends.roblox.com/v1/users/{user_id}/friends/count", timeout=30))["count"]
        except Exception as e:
            if isinstance(e, HttpError) and e.status == 429:
                return              # это не ошибка аккаунта, просто лимит
            st["errors"] += 1
            print(f"roblox: число друзей {name} не получено: {err_text(e)}", flush=True)
            if st["errors"] >= MAX_FRIEND_ERRORS:
                st["errors"] = 0
                st["pause_until"] = time.time() + 600     # пауза 10 минут вместо вечного отключения
                print(f"roblox: друзья {name} недоступны, пауза 10 минут.", flush=True)
            return
    st["errors"] = 0

    old = st["friends"]
    if friends is not None and old is not None:
        added = sorted(friends.keys() - old.keys())
        removed = sorted(old.keys() - friends.keys())
        changed = added + removed
        if changed:
            infos = await get_users(changed)
            heads = await get_heads(changed)
            for fid in changed:
                info = infos.get(fid)
                if not (info and info[0]):
                    info = ((friends.get(fid) or old.get(fid) or ""), (info[1] if info else ""))
                await send_friend_card(name, user_id, fid, fid in added, info, heads.get(fid))
    elif st["count"] is not None and count != st["count"]:
        up = count > st["count"]
        await send(name, user_id, [f"{'➕' if up else '➖'} Друзей: {st['count']} → {count}"],
                   GREEN if up else RED)
    if friends is not None:
        st["friends"] = friends
    st["count"] = count


async def watch():
    try:
        if COOKIE:
            me = await rget("https://users.roblox.com/v1/users/authenticated")
            print(f"roblox: вход по ROBLOSECURITY как {me.get('name')} (id {me.get('id')})", flush=True)
    except Exception as e:
        print(f"roblox: не удалось проверить ключ (это не значит, что он плохой): {err_text(e)}", flush=True)
    await load_avatars()
    last_avatars = time.time()
    names = {u: await get_name(u) for u in USER_IDS}
    try:
        await _channel.send("🎮 **Roblox-логгер запущен.**\nСлежу за: " + ", ".join(names.values()) +
                            ("\nВход по ключу: да (список друзей с никами)" if COOKIE
                             else "\nВход по ключу: нет (друзья только числом)"),
                            allowed_mentions=NO_MENTIONS)
    except Exception as e:
        print("roblox: не удалось написать в канал (права бота?):", e, flush=True)
    states = {u: dict.fromkeys(("online_since", "game_since", "game_id", "game_name", "game_place"))
              for u in USER_IDS}
    friends = {u: {"friends": None, "count": None, "errors": 0, "disabled": False} for u in USER_IDS}
    fails = 0

    async def friends_loop():
        while True:
            for u in USER_IDS:
                if states[u]["online_since"] is None:
                    continue            # аккаунт не в сети: друзей не проверяем, пока не зайдёт
                try:
                    await check_friends(u, names[u], friends[u])
                except Exception as e:
                    print("roblox: ошибка проверки друзей:", err_text(e), flush=True)
            await asyncio.sleep(FRIENDS_INTERVAL)

    global _friends_task
    if _friends_task is not None:
        _friends_task.cancel()      # при перезапуске watch не плодим дубли
    _friends_task = asyncio.create_task(friends_loop())

    while True:
        try:
            res = await rget_retry("https://presence.roblox.com/v1/presence/users", {"userIds": USER_IDS})
            for p in res["userPresences"]:
                await check(p, states[p["userId"]], names[p["userId"]])
        except discord.HTTPException as e:
            # Discord ограничил наш IP: не добиваем его запросами
            print(f"roblox: Discord отвечает {e.status}, пауза 5 минут", flush=True)
            await asyncio.sleep(300)
            continue
        except Exception as e:
            fails += 1
            is429 = isinstance(e, HttpError) and e.status == 429
            print("roblox: ошибка, повторю позже:", err_text(e), flush=True)
            key = "HTTP 429" if is429 else err_text(e)      # один и тот же текст, чтобы не спамить в канал
            if fails >= 3 and key != _last_err["text"]:
                _last_err["text"] = key
                try:
                    await _channel.send(f"⚠️ Roblox не отдаёт статус: `{key[:300]}`\nПовторяю после паузы.",
                                        allowed_mentions=NO_MENTIONS)
                except Exception:
                    pass
            if fails >= 3 and not is429:
                await asyncio.sleep(min(30 * 2 ** (fails - 3), 240))   # при таймаутах паузы растут
            if is429:
                # Не запускаем в этом цикле загрузку аватарок/друзей: это тоже запросы к Roblox.
                await asyncio.sleep(max(INTERVAL, _rate_limited_until - time.monotonic()))
                continue
        else:
            fails = 0
            _last_err["text"] = None

        if time.time() - last_avatars >= AVATAR_REFRESH:
            last_avatars = time.time()
            await load_avatars()

        cooldown = max(0.0, _rate_limited_until - time.monotonic())
        await asyncio.sleep(max(INTERVAL, cooldown))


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
    global _client, _channel, _started
    if _started:
        return
    _client = client
    _channel = find_channel()
    if _channel is None:
        print("⚠️ roblox: канал не найден (проверь ROBLOX_CHANNEL_ID и права бота)", flush=True)
        return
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
        client.add_dynamic_items(CopyButton)
    except Exception as e:
        print("roblox: кнопки копирования не подключены:", e, flush=True)
    asyncio.create_task(_run())
    print(f"🎮 roblox запущен в канале #{_channel.name}, аккаунтов: {len(USER_IDS)}", flush=True)


async def _run():
    global _session
    while True:
        try:
            await watch()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("roblox: сбой, перезапуск через 60 с:", e, flush=True)
            await asyncio.sleep(60)
        finally:
            if _friends_task is not None:
                _friends_task.cancel()
            if _session is not None and not _session.closed:
                await _session.close()
            _session = None
