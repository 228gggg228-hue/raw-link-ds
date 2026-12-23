"""Roblox-логгер внутри бота: следит за аккаунтами и пишет карточки в канал «Роблокс логгер».

Настройки (Render → Environment):
  USER_ID            ID аккаунтов Roblox через запятую
  ROBLOSECURITY      ключ запасного аккаунта (по желанию, нужен для списка друзей с никами)
  ROBLOX_CHANNEL_ID  ID канала (по желанию; иначе бот ищет канал со словом «роблокс» / «roblox» / «логгер»)
  ROBLOX_PROXY       HTTP-прокси (по желанию): один или несколько, через запятую, пробел или с новой строки.
                     Подходят http://user:pass@host:port и host:port:user:pass (как в списке Webshare).
                     Бот ходит через последний рабочий прокси, при сбое сам берёт следующий,
                     а самым последним пробует напрямую (с IP Render).
  ROBLOX_IPV6        поставь 1, чтобы разрешить IPv6 (по умолчанию только IPv4)
  PROFILE_LINK_BASE  адрес сервиса, откуда берётся страница /open/ для ссылок «в приложение»
                     (по умолчанию Render сам задаёт RENDER_EXTERNAL_URL, ничего вписывать не нужно)
"""
import asyncio
import datetime
import json
import os
import re
import socket
import time
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlsplit

import aiohttp
import discord

INTERVAL = 60            # базовый интервал проверки статуса, секунды
FRIENDS_INTERVAL = 120   # секунды между проверками числа друзей (запрос крошечный)
FRIENDS_FULL_EVERY = 1800  # полный список друзей раз в полчаса, даже если число не менялось
REQUEST_TIMEOUT = 25
CONNECT_TIMEOUT = 10     # на подключение: если не вышло быстро, лучше повторить / взять другой маршрут
PRESENCE_RETRIES = 3     # быстрых повторов при таймауте/обрыве (только когда маршрут один)
ROUTE_COOLDOWN = 120     # на сколько секунд маршрут «отдыхает» после сбоя соединения
MAX_ROUTE_TRIES = 3      # сколько разных маршрутов пробуем за один запрос
KEEPALIVE = 75           # держим соединение открытым между проверками (меньше рукопожатий и трафика)
PROBE_EVERY = 1800       # диагностику связи при сбоях пишем не чаще, чем раз в 30 минут
RATE_LIMIT_FALLBACK = 60  # пауза, если Roblox не прислал Retry-After
AVATAR_REFRESH = 6 * 3600
MAX_FRIEND_ERRORS = 3

GREEN, RED, BLUE, GRAY = 0x57F287, 0xED4245, 0x5865F2, 0x747F8D
NO_MENTIONS = discord.AllowedMentions.none()


def _normalize_proxy(item):
    """host:port:user:pass и user:pass@host:port приводим к http://user:pass@host:port."""
    if item.lower().startswith("https://"):
        item = "http://" + item[8:]       # aiohttp умеет только http-прокси; до Roblox трафик всё равно шифруется
    if "://" in item:
        return item
    parts = item.split(":")
    if len(parts) == 4 and parts[1].isdigit():      # host:port:user:pass (пароль может содержать @)
        host, port, user, password = parts
        return f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
    return "http://" + item


CHANNEL_ID = int(os.environ.get("ROBLOX_CHANNEL_ID", "0") or 0)
USER_IDS = [int(x) for x in os.environ.get("USER_ID", "").split(",") if x.strip().isdigit()]
_raw_proxies = [x for x in re.split(r"[,;\s]+", os.environ.get("ROBLOX_PROXY") or "") if x]
PROXIES = [p for p in map(_normalize_proxy, _raw_proxies) if p.lower().startswith("http://")]
if len(PROXIES) != len(_raw_proxies):
    print("⚠️ roblox: часть адресов в ROBLOX_PROXY пропущена: поддерживаются только http-прокси", flush=True)
ROUTES = PROXIES + [None]        # None = напрямую, без прокси (всегда последний)
_PROXY_SECRETS = []              # пароли прокси: прячем их в логах
for _p in PROXIES:
    _pw = urlsplit(_p).password
    if _pw:
        _PROXY_SECRETS += [_pw, unquote(_pw)]
ALLOW_IPV6 = os.environ.get("ROBLOX_IPV6", "").strip() in ("1", "true", "yes")
# Дискорд пускает в кнопки только https, поэтому ссылка на профиль друга ведёт на страницу бота /open/,
# а она уже открывает приложение Roblox (roblox://). Адрес сервиса Render выдаёт сам (RENDER_EXTERNAL_URL).
APP_LINK_BASE = (os.environ.get("PROFILE_LINK_BASE") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
# Запасной путь доставки: Discord-вебхук. Если бот не смог написать в канал (или канал не найден),
# карточки уходят через вебхук. Предупреждение «ключ не работает» уходит в вебхук всегда.
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("ROBLOX_WEBHOOK_URL") or "").strip().strip('"').strip("'")
if WEBHOOK_URL and not re.match(r"^https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+", WEBHOOK_URL):
    print("⚠️ roblox: WEBHOOK_URL не похож на ссылку вебхука Discord, вебхук отключён", flush=True)
    WEBHOOK_URL = ""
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
_route = {"cur": 0}              # маршрут, который сработал последним
_route_bad = {}                  # номер маршрута -> до какого момента (monotonic) его не трогаем
_probe_state = {"last": 0.0, "task": None}
_app_page = {"ok": None, "checked": 0.0}     # доступна ли наша страница-переходник /open/


class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status} {body}"[:300])
        self.status = status


def err_text(e):
    """Текст ошибки; у таймаута он пустой, поэтому добавляем название. Пароли прокси и ключ прячем."""
    text = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    text = re.sub(r"(://)[^/@\s]+@", r"\1***@", text)
    text = re.sub(r"(/api/webhooks/\d+/)[\w-]+", r"\1***", text)
    for secret in (*_PROXY_SECRETS, COOKIE):
        if secret and len(secret) >= 4:      # совсем короткие не трогаем, чтобы не испортить текст ошибки
            text = text.replace(secret, "***")
    return text


async def _get_session():
    """Одна общая HTTP-сессия вместо новой сессии на каждый запрос."""
    global _session
    if _session is None or _session.closed:
        timeout = _make_timeout(REQUEST_TIMEOUT)
        # Только IPv4: на хостингах зависший IPv6-маршрут даёт именно такие «немые» таймауты.
        connector = aiohttp.TCPConnector(limit=10, ttl_dns_cache=300, keepalive_timeout=KEEPALIVE,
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


def _label(i):
    """Название маршрута для лога (без логина и пароля)."""
    if ROUTES[i] is None:
        return "напрямую"
    sp = urlsplit(ROUTES[i])
    return f"прокси {i + 1}/{len(PROXIES)} ({sp.hostname}:{sp.port})"


def _next_route(skip):
    """Какой маршрут пробовать: сначала последний рабочий, потом остальные по порядку.
    Маршруты, которые только что подвели, пропускаем, пока есть другие."""
    now = time.monotonic()
    order = [_route["cur"]] + [i for i in range(len(ROUTES)) if i != _route["cur"]]
    left = [i for i in order if i not in skip]
    for i in left:
        if _route_bad.get(i, 0) <= now:
            return i
    return min(left, key=lambda i: _route_bad.get(i, 0)) if left else None


def _route_ok(i):
    _route_bad.pop(i, None)
    if _route["cur"] != i:
        _route["cur"] = i
        print(f"roblox: маршрут к Roblox: {_label(i)}", flush=True)


def _route_fail(i, why, seconds=ROUTE_COOLDOWN):
    _route_bad[i] = max(_route_bad.get(i, 0), time.monotonic() + seconds)
    if len(ROUTES) > 1:             # когда маршрут один, то же самое пишет вызывающий код
        print(f"roblox: {_label(i)} не сработал ({why}), пауза {int(seconds)} с.", flush=True)


async def rget(url, data=None, timeout=None):
    """Запрос к Roblox. Идёт через рабочий маршрут (прокси или напрямую); если с соединением беда,
    берёт следующий. При HTTP 429 ставит паузу (общую, если свободных маршрутов не осталось)."""
    global COOKIE, _rate_limited_until
    method = "POST" if data is not None else "GET"
    async with _request_lock:
        wait = _rate_limited_until - time.monotonic()
        if wait > 0:
            print(f"roblox: действует ограничение запросов, жду {int(wait) + 1} с.", flush=True)
            await asyncio.sleep(wait)

        skip = set()            # маршруты, которые в этом запросе уже пробовали
        retry_same = None       # маршрут, который надо повторить: новый CSRF-токен, сброшенный ключ, старое соединение
        csrf_done = stale_done = False
        last_exc = None
        while True:
            route = retry_same if retry_same is not None else _next_route(skip)
            retry_same = None
            if route is None or (route not in skip and len(skip) >= MAX_ROUTE_TRIES):
                break
            skip.add(route)

            headers = {"User-Agent": "RobloxLogger/1.0"}
            if COOKIE:
                headers["Cookie"] = f".ROBLOSECURITY={COOKIE}"
                if _csrf["token"]:
                    headers["x-csrf-token"] = _csrf["token"]
            session = await _get_session()
            extra = {"timeout": _make_timeout(timeout)} if timeout else {}
            if ROUTES[route]:
                extra["proxy"] = ROUTES[route]
            try:
                resp = await session.request(method, url, json=data, headers=headers, **extra)
            except aiohttp.ClientConnectorError as e:
                # Не смогли подключиться (отказ, нет маршрута, DNS): маршрут не работает.
                last_exc = e
                _route_fail(route, err_text(e))
                continue
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as e:
                # Чаще всего это старое keep-alive соединение, которое сервер закрыл, пока мы молчали.
                if not stale_done:
                    stale_done = True
                    retry_same = route
                    continue
                last_exc = e
                _route_fail(route, err_text(e))
                continue
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                last_exc = e
                _route_fail(route, err_text(e))
                continue

            async with resp as r:
                if r.status != 429:
                    _route_ok(route)            # ответ пришёл, значит связь по этому маршруту есть
                if r.status == 200:
                    return await r.json(content_type=None)

                body = (await r.text())[:200].replace("\n", " ")
                token = r.headers.get("x-csrf-token")
                if r.status == 403 and token and not csrf_done:
                    _csrf["token"] = token
                    csrf_done = True
                    retry_same = route
                    continue

                if r.status == 429:
                    delay = _retry_after_seconds(r.headers.get("Retry-After"))
                    now = time.monotonic()
                    _route_bad[route] = max(_route_bad.get(route, 0), now + delay)
                    has_other = len(skip) < MAX_ROUTE_TRIES and any(
                        i not in skip and _route_bad.get(i, 0) <= now for i in range(len(ROUTES)))
                    if has_other:
                        # Лимит у Roblox считается по IP: у другого маршрута он может быть свободен.
                        print(f"roblox: HTTP 429 ({_label(route)}), пробую другой маршрут", flush=True)
                        continue
                    _rate_limited_until = max(_rate_limited_until, now + delay)
                    print(f"roblox: HTTP 429; следующий запрос не раньше чем через {int(delay)} с.", flush=True)
                    raise HttpError(429, f"rate limited; пауза {int(delay)} с. {body}")

                if r.status == 401 and COOKIE:
                    COOKIE = None
                    print("ROBLOSECURITY недействителен (HTTP 401): статус игроков без входа недоступен, "
                          "нужен новый ключ.", flush=True)
                    await notify_cookie_lost()
                    retry_same = route
                    continue
                raise HttpError(r.status, body)

        raise last_exc if last_exc is not None else HttpError(0, "нет доступных маршрутов")


async def rget_retry(url, data=None, timeout=None, tries=None):
    """rget + быстрые повторы при таймауте/обрыве соединения (но не при HTTP-ошибках).
    Если маршрутов несколько, rget и так перебирает их сам, поэтому повторов не делаем."""
    tries = tries or (PRESENCE_RETRIES if len(ROUTES) == 1 else 1)
    for i in range(tries):
        try:
            return await rget(url, data, timeout)
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            if i == tries - 1:
                raise
            print(f"roblox: {err_text(e)} при запросе {url.split('?')[0]}, быстрый повтор {i + 2}/{tries}", flush=True)
            await asyncio.sleep(2 + 3 * i)


async def _probe_host(host):
    """DNS → TCP → TLS до хоста по шагам, чтобы было видно, где именно рвётся связь."""
    loop = asyncio.get_running_loop()
    steps = []
    t0 = time.monotonic()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM), 5)
        ip = infos[0][4][0]
        steps.append(f"DNS ок {time.monotonic() - t0:.1f}с ({ip})")
    except Exception as e:
        return f"{host}: DNS {err_text(e)} за {time.monotonic() - t0:.1f}с"
    for name, kwargs, limit in (("TCP", {}, 5), ("TLS", {"ssl": True, "server_hostname": host}, 8)):
        t0 = time.monotonic()
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, 443, **kwargs), limit)
            writer.close()
            steps.append(f"{name} ок {time.monotonic() - t0:.1f}с")
        except Exception as e:
            steps.append(f"{name} {err_text(e)} за {time.monotonic() - t0:.1f}с")
            break
    return f"{host}: " + ", ".join(steps)


async def _probe():
    """Диагностика связи без прокси: DNS/TCP/TLS до Roblox и до Discord (для сравнения),
    задержка цикла событий и наш внешний IP. Запускается один раз за серию сбоев."""
    try:
        t0 = time.monotonic()
        await asyncio.sleep(0.2)
        lag = time.monotonic() - t0 - 0.2
        results = await asyncio.gather(*(_probe_host(h) for h in
                                         ("presence.roblox.com", "users.roblox.com", "discord.com")))
        ip = "не узнал"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8),
                                             connector=aiohttp.TCPConnector(family=socket.AF_INET)) as s:
                async with s.get("https://api.ipify.org") as r:
                    ip = (await r.text()).strip()[:45]
        except Exception as e:
            ip = f"не узнал ({err_text(e)})"
        print("roblox: ДИАГНОСТИКА СВЯЗИ (напрямую, без прокси)", flush=True)
        print(f"roblox:   наш внешний IP: {ip}", flush=True)
        print(f"roblox:   задержка цикла: {lag:.2f}с (больше 1с значит, что бот сам тормозит)", flush=True)
        for line in results:
            print(f"roblox:   {line}", flush=True)
    except Exception as e:
        print("roblox: диагностика не удалась:", err_text(e), flush=True)


def _maybe_probe():
    if time.time() - _probe_state["last"] < PROBE_EVERY:
        return
    _probe_state["last"] = time.time()
    _probe_state["task"] = asyncio.create_task(_probe())


async def post_webhook(content=None, embed=None):
    """Отправка через вебхук Discord (без подключения бота). True, если дошло."""
    if not WEBHOOK_URL:
        return False
    body = {"allowed_mentions": {"parse": []}}
    if content:
        body["content"] = content[:2000]
    if embed is not None:
        body["embeds"] = [embed.to_dict() if hasattr(embed, "to_dict") else embed]
    try:
        session = await _get_session()       # напрямую, без ключа Roblox
        async with session.post(WEBHOOK_URL, json=body, timeout=_make_timeout(15)) as r:
            if r.status in (200, 204):
                return True
            print(f"roblox: вебхук ответил HTTP {r.status}", flush=True)
    except Exception as e:
        print("roblox: вебхук не сработал:", err_text(e), flush=True)
    return False


async def deliver(content=None, embed=None, view=None):
    """Пишет в канал бота; если не вышло (или канала нет), пробует вебхук. Ошибка только если не вышло нигде."""
    err = None
    if _channel is not None:
        try:
            kw = {"allowed_mentions": NO_MENTIONS}
            if content:
                kw["content"] = content
            if embed is not None:
                kw["embed"] = embed
            if view is not None:
                kw["view"] = view
            await _channel.send(**kw)
            return
        except Exception as e:
            err = e
            print("roblox: канал не принял сообщение:", err_text(e), flush=True)
    if await post_webhook(content, embed):
        return
    if err is not None:
        raise err
    raise RuntimeError("нет ни канала, ни рабочего вебхука")


async def notify_cookie_lost():
    embed = discord.Embed(
            title="⚠️ Ключ запасного аккаунта не работает",
            description="Roblox показывает, кто в сети, только залогиненным, поэтому **слежение сейчас остановлено** "
                        "(число друзей бот пока видит).\n\n"
                        "**Что сделать:** войди в запасной аккаунт, скопируй новый ключ `.ROBLOSECURITY`, "
                        "замени `ROBLOSECURITY` в Render → Environment и сохрани: бот перезапустится сам.\n\n"
                        "**Важно:** не нажимай «Выйти» в этом аккаунте: выход отключает ключ. "
                        "Ключ скопировал — просто закрой вкладку.",
            color=0xFEE75C)
    sent = False
    if _channel is not None:
        try:
            await _channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
            sent = True
        except Exception as e:
            print("roblox: не удалось отправить предупреждение в канал:", err_text(e), flush=True)
    if WEBHOOK_URL:          # это важное сообщение: дублируем через вебхук, даже если в канал дошло
        sent = await post_webhook(embed=embed) or sent
    if not sent:
        print("roblox: предупреждение о ключе никуда не отправлено", flush=True)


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


def web_profile_url(user_id):
    return f"https://www.roblox.com/users/{user_id}/profile"


async def app_profile_url(user_id):
    """Ссылка, которая открывает профиль в приложении Roblox (через страницу-переходник бота).
    Если страница недоступна, отдаём обычную ссылку на сайт. Доступность проверяем сами и помним результат."""
    web = web_profile_url(user_id)
    if not APP_LINK_BASE:
        return web
    now = time.monotonic()
    if _app_page["ok"] is None or (not _app_page["ok"] and now - _app_page["checked"] > 300):
        _app_page["checked"] = now
        try:
            session = await _get_session()       # напрямую и без ключа Roblox: это запрос к нашему же сервису
            async with session.get(f"{APP_LINK_BASE}/open/?u=1", timeout=_make_timeout(15)) as r:
                _app_page["ok"] = r.status == 200
                reason = f"HTTP {r.status}"
        except Exception as e:
            _app_page["ok"] = False
            reason = err_text(e)
        if not _app_page["ok"]:
            print(f"roblox: страница {APP_LINK_BASE}/open/ недоступна ({reason}), "
                  "ссылки на друзей пока ведут на сайт.", flush=True)
    return f"{APP_LINK_BASE}/open/?u={user_id}" if _app_page["ok"] else web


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
    await deliver(embed=card(name, user_id, lines, color, fields))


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
            print(f"roblox: аватарки ({kind}) не загружены: {err_text(e)}", flush=True)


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
        print("roblox: название игры не узнал:", err_text(e), flush=True)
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
        print("roblox: имена друзей не получены:", err_text(e), flush=True)
        return {}


async def get_heads(ids):
    if not ids:
        return {}
    try:
        data = (await rget("https://thumbnails.roblox.com/v1/users/avatar-headshot"
                           f"?userIds={','.join(str(i) for i in ids)}&size=150x150&format=Png&isCircular=false"))["data"]
        return {it["targetId"]: it["imageUrl"] for it in data if it.get("imageUrl")}
    except Exception as e:
        print("roblox: аватарки друзей не получены:", err_text(e), flush=True)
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


def friend_view(nick, username, url, web_url=None):
    """Кнопки под карточкой: скопировать ник, скопировать юзернейм, открыть профиль (в приложении) и на сайте."""
    v = discord.ui.View(timeout=None)
    if nick:
        v.add_item(CopyButton("n", nick))
    if username:
        v.add_item(CopyButton("u", username))
    v.add_item(discord.ui.Button(label="Профиль", emoji="🔗", style=discord.ButtonStyle.link, url=url))
    if web_url and web_url != url:        # запасной путь: если страница-переходник не сработала
        v.add_item(discord.ui.Button(label="Сайт", emoji="🌐", style=discord.ButtonStyle.link, url=web_url))
    return v


async def send_friend_card(owner, owner_id, friend_id, added, info, head):
    username, display = info or ("", "")
    nick = display or username or f"id {friend_id}"
    web_url = web_profile_url(friend_id)
    url = await app_profile_url(friend_id)          # открывает приложение Roblox; запасной вариант: сайт
    lines = [f"**Ник:** {nick}"]
    if username:
        lines.append(f"**Юзер:** @{username}")
    lines += ["", "➕ **Появился в друзьях**" if added else "➖ **Пропал из друзей**"]
    e = discord.Embed(description="\n".join(lines), color=GREEN if added else RED,
                      timestamp=datetime.datetime.now(datetime.timezone.utc))
    e.set_author(name=nick, url=url, icon_url=head)
    if BUSTS.get(owner_id):
        e.set_thumbnail(url=BUSTS[owner_id])
    await deliver(embed=e, view=friend_view(nick, username, url, web_url))


async def check_friends(user_id, name, st):
    if time.time() < st.get("pause_until", 0):
        return
    if _rate_limited_until > time.monotonic():
        return                      # Roblox просил подождать: друзей пропускаем
    try:
        # Дёшево: только число друзей. Полный список берём, когда число изменилось (или при первой проверке).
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
    want_list = bool(COOKIE) and user_id not in _hidden and (
        old is None or count != st["count"] or st.get("retry", 0) > 0
        or time.time() - st.get("full_at", 0.0) > FRIENDS_FULL_EVERY)
    friends = await fetch_friends(user_id, name) if want_list else None
    if want_list and friends is None and user_id not in _hidden:
        return      # список не получился (ошибка или лимит): число не запоминаем, в следующий раз попробуем снова

    if friends is not None:
        st["full_at"] = time.time()
        if old is None:
            print(f"roblox: друзья {name}: {len(friends)}, слежу за изменениями", flush=True)
        else:
            added = sorted(friends.keys() - old.keys())
            removed = sorted(old.keys() - friends.keys())
            changed = added + removed
            if changed:
                st["retry"] = 0
                print(f"roblox: друзья {name}: добавились {len(added)}, пропали {len(removed)}", flush=True)
                infos = await get_users(changed)
                heads = await get_heads(changed)
                for fid in changed:
                    info = infos.get(fid)
                    if not (info and info[0]):
                        info = ((friends.get(fid) or old.get(fid) or ""), (info[1] if info else ""))
                    await send_friend_card(name, user_id, fid, fid in added, info, heads.get(fid))
            elif count != st["count"]:
                # Число изменилось, а в списке пока то же самое: Roblox мог отдать старый список. Перепроверим.
                st["retry"] = 3
            elif st.get("retry", 0) > 0:
                st["retry"] -= 1
        st["friends"] = friends
    elif st["count"] is not None and count != st["count"]:
        # список недоступен (нет ключа или закрыт): сообщаем только число
        up = count > st["count"]
        await send(name, user_id, [f"{'➕' if up else '➖'} Друзей: {st['count']} → {count}"],
                   GREEN if up else RED)
    elif st["count"] is None:
        print(f"roblox: друзья {name}: {count} (только число), слежу за изменениями", flush=True)
    st["count"] = count


def status_warning(e):
    """Для ошибки опроса статуса: (ключ против повторов, текст предупреждения в канал)."""
    if isinstance(e, HttpError) and e.status == 429:
        return "HTTP 429", "⚠️ Roblox не отдаёт статус: `HTTP 429`\nПовторяю после паузы."
    if isinstance(e, HttpError) and e.status == 401 and not COOKIE:
        return ("нужен ключ ROBLOSECURITY",
                "⚠️ Roblox показывает, кто в сети, только залогиненным, а рабочего ключа сейчас нет, "
                "поэтому слежение остановлено.\nЗамени `ROBLOSECURITY` в Render → Environment, бот перезапустится сам.")
    key = err_text(e)
    return key, f"⚠️ Roblox не отдаёт статус: `{key[:300]}`\nПовторяю после паузы."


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
        await deliver("🎮 **Roblox-логгер запущен.**\nСлежу за: " + ", ".join(names.values()) +
                            ("\nВход по ключу: да (список друзей с никами)" if COOKIE
                             else "\nВход по ключу: нет (без него Roblox не покажет, кто в сети: нужен ROBLOSECURITY)"))
    except Exception as e:
        print("roblox: не удалось написать в канал (права бота?):", e, flush=True)
    states = {u: dict.fromkeys(("online_since", "game_since", "game_id", "game_name", "game_place"))
              for u in USER_IDS}
    friends = {u: {"friends": None, "count": None, "errors": 0, "disabled": False} for u in USER_IDS}
    fails = 0

    async def friends_loop():
        while True:
            for u in USER_IDS:          # все аккаунты, в сети они или нет: друзья добавляются и без захода в игру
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
            if isinstance(e, (asyncio.TimeoutError, aiohttp.ClientError)):
                _maybe_probe()
            key, warning = status_warning(e)      # один и тот же ключ, чтобы не спамить в канал
            if fails >= 3 and key != _last_err["text"]:
                _last_err["text"] = key
                try:
                    await deliver(warning)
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
        if not WEBHOOK_URL:
            print("⚠️ roblox: канал не найден (проверь ROBLOX_CHANNEL_ID и права бота)", flush=True)
            return
        print("⚠️ roblox: канал не найден, пишу через вебхук", flush=True)
    if not USER_IDS:
        print("⚠️ roblox: не задана переменная USER_ID", flush=True)
        try:
            await deliver("⚠️ Roblox-логгер не запущен: в Render → Environment нет переменной `USER_ID` "
                          "(ID аккаунтов Roblox через запятую).")
        except Exception as e:
            print("roblox: не удалось написать в канал:", e, flush=True)
        return
    _started = True
    if PROXIES:
        print(f"roblox: маршруты к Roblox: {len(PROXIES)} прокси, последним пробую напрямую", flush=True)
    else:
        print("roblox: прокси не заданы (ROBLOX_PROXY), иду напрямую с IP Render", flush=True)
    try:
        client.add_dynamic_items(CopyButton)
    except Exception as e:
        print("roblox: кнопки копирования не подключены:", e, flush=True)
    asyncio.create_task(_run())
    where = f"в канале #{_channel.name}" if _channel is not None else "через вебхук"
    print(f"🎮 roblox запущен {where}, аккаунтов: {len(USER_IDS)}" + (", вебхук-запас включён" if WEBHOOK_URL else ""), flush=True)


async def _run():
    global _session
    while True:
        try:
            await watch()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("roblox: сбой, перезапуск через 60 с:", err_text(e), flush=True)
            await asyncio.sleep(60)
        finally:
            if _friends_task is not None:
                _friends_task.cancel()
            if _session is not None and not _session.closed:
                await _session.close()
            _session = None
