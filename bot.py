import discord
import os
import re
import aiohttp
import zipfile
import io
import asyncio
import time

try:
    from tempmail import handler as tempmail   # отдельная папка для канала с почтой
except Exception as e:
    tempmail = None
    print(f"⚠️ Модуль tempmail не подключён: {e}")

try:
    from roblox import handler as roblox   # отдельная папка: Roblox-логгер
except Exception as e:
    roblox = None
    print(f"⚠️ Модуль roblox не подключён: {e}")

intents = discord.Intents.default()
intents.message_content = True

client = discord.Client(intents=intents)

# ==========================================
# ПАУЗА, КОГДА DISCORD БЛОКИРУЕТ IP (429, Cloudflare 1015)
# ==========================================
# Действует на вход, сообщения и реакции. Пока идёт пауза, запросы ждут своей очереди,
# а не стучатся в Discord снова. Паузы растут: 5, 10, 20, 30 минут.
BLOCK = {"until": 0.0, "pause": 300}
_discord_request = discord.http.HTTPClient.request


async def guarded_request(self, route, **kwargs):
    while True:
        wait = BLOCK["until"] - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
            continue
        try:
            result = await _discord_request(self, route, **kwargs)
        except discord.HTTPException as e:
            if e.status != 429:
                raise
            now = time.monotonic()
            if now >= BLOCK["until"]:      # несколько запросов могли получить отказ разом: считаем один раз
                BLOCK["until"] = now + BLOCK["pause"]
                print(f"⚠️ Discord заблокировал IP сервера (429). Пауза {BLOCK['pause'] // 60} мин.", flush=True)
                BLOCK["pause"] = min(BLOCK["pause"] * 2, 1800)
            if kwargs.get("files") or kwargs.get("form"):
                # запрос с файлом повторить нельзя: отдаём короткую ошибку вместо HTML-страницы
                raise discord.HTTPException(e.response, "Discord временно заблокировал IP сервера") from None
            continue
        BLOCK["pause"] = 300
        return result


discord.http.HTTPClient.request = guarded_request

MY_CHANNEL_ID = 1558758327377338460
GIF_URL = "https://i.imgur.com/iZuWJ2h.gif"
FILE_GIF_URL = "https://i.imgur.com/O7diHFX.gif"
PASTEFY_GIF_URL = "https://i.imgur.com/IzDu2Os.gif"
DELETE_EMOJI = "🗑️"  # реакция, по нажатию на которую сообщение удаляется
FAV_CHANNEL_ID = 0  # можно оставить 0: бот найдёт канал, в названии которого есть «избран»
URL_PATTERN = re.compile(r'https?://[^\s<>"]+')


def to_raw(link: str) -> str:
    clean = link.split("?")[0].split("#")[0].rstrip("/")

    if re.match(r"https?://(raw|gist)\.githubusercontent\.com/", clean):
        return clean

    m = re.match(r"https?://gist\.github\.com/([^/]+)/([0-9a-fA-F]+)(/raw.*)?$", clean)
    if m:
        user, gist_id, tail = m.groups()
        return f"https://gist.githubusercontent.com/{user}/{gist_id}{tail or '/raw'}"

    m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/(?:blob|raw)/(.+)$", clean)
    if m:
        user, repo, path = m.groups()
        return f"https://raw.githubusercontent.com/{user}/{repo}/{path}"

    m = re.match(r"https?://pastefy\.app/([^/]+)(/raw)?$", clean)
    if m:
        return f"https://pastefy.app/{m.group(1)}/raw"

    m = re.match(r"https?://pastebin\.com/(?:raw/)?([A-Za-z0-9]+)$", clean)
    if m:
        return f"https://pastebin.com/raw/{m.group(1)}"

    m = re.match(r"https?://doitenroi\.win/paste/([A-Za-z0-9]+)(/raw)?$", clean)
    if m:
        return f"https://doitenroi.win/paste/{m.group(1)}/raw"

    m = re.match(r"https?://pastee\.dev/(?:p|r)/([A-Za-z0-9]+)(?:/\d+)?$", clean)
    if m:
        return f"https://pastee.dev/r/{m.group(1)}/0"

    return link


def to_normal(link: str) -> str:
    clean = link.split("?")[0].split("#")[0].rstrip("/")

    m = re.match(r"https?://gist\.(?:githubusercontent|github)\.com/([^/]+)/([0-9a-fA-F]+)(/.*)?$", clean)
    if m:
        return f"https://gist.github.com/{m.group(1)}/{m.group(2)}"

    m = re.match(r"https?://raw\.githubusercontent\.com/([^/]+)/([^/]+)/(.+)$", clean)
    if m:
        user, repo, path = m.groups()
        path = re.sub(r"^refs/(heads|tags)/", "", path)
        return f"https://github.com/{user}/{repo}/blob/{path}"

    m = re.match(r"https?://pastefy\.app/([^/]+)/raw$", clean)
    if m:
        return f"https://pastefy.app/{m.group(1)}"

    m = re.match(r"https?://pastebin\.com/raw/([A-Za-z0-9]+)$", clean)
    if m:
        return f"https://pastebin.com/{m.group(1)}"

    m = re.match(r"https?://doitenroi\.win/paste/([A-Za-z0-9]+)/raw$", clean)
    if m:
        return f"https://doitenroi.win/paste/{m.group(1)}"

    m = re.match(r"https?://pastee\.dev/r/([A-Za-z0-9]+)(?:/\d+)?$", clean)
    if m:
        return f"https://pastee.dev/p/{m.group(1)}"

    return link


def link_name(link: str) -> str:
    parts = [p for p in to_raw(link).split("?")[0].split("/") if p]
    if parts and parts[-1] in ("raw", "0") and len(parts) > 3:
        return parts[-2]
    return parts[-1] if parts else "file"


def wrap_loadstring(link: str) -> str:
    return f'loadstring(game:HttpGet("{to_raw(link)}"))()'


async def fetch_content(link: str) -> str:
    async with aiohttp.ClientSession() as session:
        async with session.get(link) as resp:
            if resp.status != 200: raise Exception(f"HTTP {resp.status}")
            return await resp.text()


async def upload_to_pastefy(content: str, filename: str = "file.lua") -> str:
    url = "https://pastefy.app/api/v2/paste"
    payload = {"content": content, "title": filename, "visibility": "UNLISTED"}
    async with aiohttp.ClientSession() as session:
        async with session.post(url, json=payload) as resp:
            if resp.status not in (200, 201): raise Exception(f"Pastefy HTTP {resp.status}")
            data = await resp.json()
            paste_id = data.get("paste", {}).get("id") or data.get("id")
            return f"https://pastefy.app/{paste_id}"


HACKER_CAT = "<a:hacker_cat:1577302484395761694>"
GHOST = "<a:ghost:1577301026019483679>"
PUMPKIN_CAT = "<a:pumpkin_cat:1577302480990249040>"
DETECTIVE = "<:detective:1577302486790836295>"
HONEY_BEAR = "<a:honey_bear:1577309111140356126>"


def find_fav_channel(guild):
    if FAV_CHANNEL_ID:
        return client.get_channel(FAV_CHANNEL_ID)
    if guild is None: return None
    for ch in guild.text_channels:
        if "избран" in ch.name.lower():
            return ch
    return None


async def save_favorite(interaction: discord.Interaction, text, data: bytes = None, filename: str = None, defer: bool = True):
    if defer:
        await interaction.response.defer(ephemeral=True, thinking=True)
    channel = find_fav_channel(interaction.guild)
    if channel is None:
        await interaction.followup.send("❌ Не нашёл канал «избранные». Проверь название и права бота.", ephemeral=True)
        return
    try:
        kwargs = {}
        if data:
            kwargs["file"] = discord.File(io.BytesIO(data), filename=filename or "file.txt")
        await channel.send(content=text or None, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        await interaction.followup.send(f"⭐ Сохранено в {channel.mention}", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Не удалось сохранить: `{e}`", ephemeral=True)


class ZipSelect(discord.ui.Select):
    def __init__(self, files_data):
        self.files_data = files_data
        options = []
        for name in list(files_data.keys())[:25]:
            options.append(discord.SelectOption(label=name[:100], description="Нажми, чтобы посмотреть"))
        super().__init__(placeholder="Выбери файл из архива...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        chosen_file = self.values[0]
        content_bytes = self.files_data[chosen_file]
        try:
            text_content = content_bytes.decode('utf-8')
            if len(text_content) > 1900:
                filename = f"{chosen_file.split('/')[-1]}.txt"
                with open(filename, "w", encoding="utf-8") as f:
                    f.write(text_content)
                await interaction.response.send_message(f"📄 Файл `{chosen_file}` слишком большой, вот он в .txt:", file=discord.File(filename))
            else:
                await interaction.response.send_message(f"📄 **Содержимое {chosen_file}:**\n```\n{text_content}\n```")
        except UnicodeDecodeError:
            await interaction.response.send_message(f"❌ Файл `{chosen_file}` — бинарный, не могу показать текст.")

class ZipView(discord.ui.View):
    def __init__(self, files_data):
        super().__init__(timeout=300)
        self.add_item(ZipSelect(files_data))

class ZipFileView(discord.ui.View):
    def __init__(self, content_bytes, filename):
        super().__init__(timeout=None)
        self.content_bytes = content_bytes
        self.filename = filename

    @discord.ui.button(label="ZIP", emoji=HONEY_BEAR, style=discord.ButtonStyle.primary)
    async def open_zip(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        files_data = {}
        try:
            with zipfile.ZipFile(io.BytesIO(self.content_bytes)) as z:
                for file_info in z.infolist():
                    if not file_info.is_dir():
                        files_data[file_info.filename] = z.read(file_info.filename)
            if not files_data:
                await interaction.followup.send("❌ Архив пуст.")
                return
            view = ZipView(files_data)
            await interaction.followup.send(f"📦 **Файлы в архиве `{self.filename}`:**\nВыбери файл из списка ниже:", view=view)
        except zipfile.BadZipFile:
            await interaction.followup.send("❌ Это не ZIP архив или он поврежден.")
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка при чтении ZIP: `{e}`")


    @discord.ui.button(label="В избранное", emoji="⭐", style=discord.ButtonStyle.secondary)
    async def favorite(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save_favorite(interaction, f"⭐ Архив `{self.filename}`", self.content_bytes, self.filename)


class FileView(discord.ui.View):
    def __init__(self, content: str, filename: str):
        super().__init__(timeout=None)
        self.content = content
        self.filename = filename

    @discord.ui.button(label=".txt", emoji=GHOST, style=discord.ButtonStyle.secondary, row=0)
    async def save_txt(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        base = (self.filename or "file").rsplit(".", 1)[0]
        txt_name = f"{base}.txt"
        with open(txt_name, "w", encoding="utf-8") as f: f.write(self.content)
        await interaction.followup.send(file=discord.File(txt_name))

    @discord.ui.button(label=".lua", emoji=GHOST, style=discord.ButtonStyle.secondary, row=0)
    async def save_lua(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        base = (self.filename or "file").rsplit(".", 1)[0]
        lua_name = f"{base}.lua"
        with open(lua_name, "w", encoding="utf-8") as f: f.write(self.content)
        await interaction.followup.send(file=discord.File(lua_name))

    @discord.ui.button(label="Pastefy", emoji=PUMPKIN_CAT, style=discord.ButtonStyle.primary, row=1)
    async def make_pastefy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            paste_link = await upload_to_pastefy(self.content, self.filename or "file.lua")
            view = LinkView(paste_link)
            embed = discord.Embed(); embed.set_image(url=PASTEFY_GIF_URL)
            await interaction.followup.send(paste_link, view=view, embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка Pastefy: `{e}`")


    @discord.ui.button(label="В избранное", emoji="⭐", style=discord.ButtonStyle.secondary, row=2)
    async def favorite(self, interaction: discord.Interaction, button: discord.ui.Button):
        name = self.filename or "file.txt"
        await save_favorite(interaction, None, self.content.encode("utf-8"), name)


class LinkView(discord.ui.View):
    def __init__(self, link: str):
        super().__init__(timeout=None)
        self.link = link

    @discord.ui.button(label="RAW", emoji=HACKER_CAT, style=discord.ButtonStyle.primary, row=0)
    async def make_raw(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(to_raw(self.link))

    @discord.ui.button(label="R̶A̶W̶", emoji=HACKER_CAT, style=discord.ButtonStyle.success, row=0)
    async def make_normal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(to_normal(self.link))

    @discord.ui.button(label=".txt", emoji=GHOST, style=discord.ButtonStyle.secondary, row=1)
    async def send_file(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            content = await fetch_content(to_raw(self.link))
            filename = link_name(self.link) or "file.txt"
            if "." not in filename: filename += ".txt"
            with open(filename, "w", encoding="utf-8") as f: f.write(content)
            await interaction.followup.send(file=discord.File(filename))
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка при скачивании: `{e}`")

    @discord.ui.button(label=".txt.lua", emoji=GHOST, style=discord.ButtonStyle.secondary, row=1)
    async def send_lua(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            content = await fetch_content(to_raw(self.link))
            base = link_name(self.link) or "file"
            filename = f"{base.rsplit('.', 1)[0]}.lua"
            with open(filename, "w", encoding="utf-8") as f: f.write(content)
            await interaction.followup.send(file=discord.File(filename))
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка при скачивании: `{e}`")

    @discord.ui.button(label="Pastefy", emoji=PUMPKIN_CAT, style=discord.ButtonStyle.primary, row=2)
    async def make_pastefy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            content = await fetch_content(to_raw(self.link))
            filename = link_name(self.link) or "file.lua"
            paste_link = await upload_to_pastefy(content, filename)
            await interaction.followup.send(paste_link)
        except Exception as e:
            await interaction.followup.send(f"❌ Ошибка Pastefy: `{e}`")

    @discord.ui.button(label="loadstring", emoji=DETECTIVE, style=discord.ButtonStyle.danger, row=2)
    async def make_loadstring(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(wrap_loadstring(self.link))


    @discord.ui.button(label="В избранное", emoji="⭐", style=discord.ButtonStyle.secondary, row=3)
    async def favorite(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw_link = to_raw(self.link)
        normal_link = to_normal(self.link)
        text = f"**Без raw:** <{normal_link}>\n**Raw:** <{raw_link}>"
        data, filename = None, None
        try:
            content = await asyncio.wait_for(fetch_content(raw_link), timeout=25)
            data = content.encode("utf-8")
            base = link_name(raw_link) or "file"
            filename = base.rsplit(".", 1)[0] + ".txt"
        except Exception as e:
            text += f"\n(файл .txt сделать не удалось: `{e}`)"
        await save_favorite(interaction, text, data, filename, defer=False)


class ClearConfirmView(discord.ui.View):
    def __init__(self, author_id: int):
        super().__init__(timeout=30)
        self.author_id = author_id
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("Эта кнопка не для тебя.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if self.message:
            try: await self.message.delete()
            except Exception: pass

    @discord.ui.button(label="Да, очистить", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="🧹 Очищаю чат, это может занять время...", view=None)
        msg = interaction.message
        try:
            deleted = await interaction.channel.purge(
                limit=None,
                check=lambda m: not m.pinned and m.id != msg.id,
            )
            await msg.edit(content=f"✅ Удалено сообщений: {len(deleted)}")
        except Exception as e:
            await msg.edit(content=f"❌ Не удалось очистить: `{e}`")
        await asyncio.sleep(5)
        try: await msg.delete()
        except Exception: pass

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Отменено.", view=None)
        await asyncio.sleep(3)
        try: await interaction.message.delete()
        except Exception: pass


@client.event
async def on_ready():
    print(f'Бот {client.user} запущен и готов к работе!')
    if tempmail:
        try:
            await tempmail.setup(client)
        except Exception as e:
            print(f"⚠️ tempmail: ошибка запуска: {e}")
    if roblox:
        try:
            await roblox.setup(client)
        except Exception as e:
            print(f"⚠️ roblox: ошибка запуска: {e}")


def is_fav_channel(channel) -> bool:
    if FAV_CHANNEL_ID:
        return channel.id == FAV_CHANNEL_ID
    return isinstance(channel, discord.TextChannel) and "избран" in channel.name.lower()


async def add_delete_reaction(message):
    try:
        await message.add_reaction(DELETE_EMOJI)
    except Exception:
        pass


@client.event
async def on_raw_reaction_add(payload):
    if payload.user_id == client.user.id: return
    if str(payload.emoji) != DELETE_EMOJI: return

    channel = client.get_channel(payload.channel_id)
    if channel is None:
        if payload.channel_id != MY_CHANNEL_ID: return
        channel = await client.fetch_channel(payload.channel_id)
    if payload.channel_id != MY_CHANNEL_ID and not is_fav_channel(channel): return
    partial = channel.get_partial_message(payload.message_id)
    member = payload.member

    # удалять могут только те, у кого есть право «Управлять сообщениями»
    if member is None or not member.guild_permissions.manage_messages:
        try: await partial.remove_reaction(payload.emoji, discord.Object(id=payload.user_id))
        except Exception: pass
        return

    try:
        await partial.delete()
    except discord.NotFound:
        pass
    except Exception as e:
        print(f"⚠️ Не удалось удалить сообщение: {e}")


@client.event
async def on_message(message):
    if tempmail and tempmail.is_mail_channel(message.channel):
        await tempmail.on_message(message)
        return
    in_fav = is_fav_channel(message.channel)
    if message.channel.id != MY_CHANNEL_ID and not in_fav: return
    asyncio.create_task(add_delete_reaction(message))
    if in_fav: return  # в избранных только реакция, команды и кнопки не работают
    if message.author == client.user: return

    if message.content.strip().lower() in ("!clear", "!очистить"):
        if message.guild is None: return
        if not message.author.guild_permissions.manage_messages:
            await message.reply("❌ Эта команда только для тех, у кого есть право «Управлять сообщениями».")
            return
        my_perms = message.channel.permissions_for(message.guild.me)
        if not (my_perms.manage_messages and my_perms.read_message_history):
            await message.reply("❌ Боту нужны права «Управлять сообщениями» и «Читать историю сообщений» в этом канале.")
            return
        view = ClearConfirmView(message.author.id)
        view.message = await message.reply(
            "⚠️ Удалить **все** сообщения в этом канале? Закреплённые останутся. Это нельзя отменить.",
            view=view,
        )
        return

    target = message
    if message.reference is not None:
        resolved = message.reference.resolved
        target = resolved if isinstance(resolved, discord.Message) else await message.channel.fetch_message(message.reference.message_id)

    content = (target.content or "").strip()

    if target.attachments:
        attachment = target.attachments[0]
        if attachment.filename.lower().endswith('.zip'):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(attachment.url) as resp:
                        if resp.status != 200: return
                        raw_bytes = await resp.read()
            except Exception: return
            view = ZipFileView(raw_bytes, attachment.filename)
            embed = discord.Embed(title="📦 ZIP Архив", description="Нажми на кнопку, чтобы просмотреть файлы.")
            await message.reply(f"Обнаружен архив `{attachment.filename}`!", view=view, embed=embed)
            return

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(attachment.url) as resp:
                    if resp.status != 200: return
                    file_content = (await resp.read()).decode('utf-8')
        except UnicodeDecodeError:
            await message.reply("❌ Файл бинарный, не могу прочитать.")
            return
        except Exception: return

        view = FileView(file_content, attachment.filename)
        embed = discord.Embed(); embed.set_image(url=FILE_GIF_URL)
        await message.reply("Что сделать с этим файлом?", view=view, embed=embed)
        return

    match = URL_PATTERN.search(content)
    if match:
        link = match.group(0)
        if link.lower().endswith('.zip'):
            await message.reply("⏳ Скачиваю архив по ссылке...")
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(link) as resp:
                        if resp.status != 200:
                            await message.reply(f"❌ Не удалось скачать (HTTP {resp.status})")
                            return
                        raw_bytes = await resp.read()
                filename = link.split("/")[-1].split("?")[0]
                view = ZipFileView(raw_bytes, filename)
                embed = discord.Embed(title="📦 ZIP Архив по ссылке", description="Нажми на кнопку, чтобы просмотреть файлы.")
                await message.reply("Обнаружен архив!", view=view, embed=embed)
            except Exception as e:
                await message.reply(f"❌ Ошибка: `{e}`")
            return

        view = LinkView(link)
        embed = discord.Embed(); embed.set_image(url=GIF_URL)
        await message.reply("Что сделать с этой ссылкой?", view=view, embed=embed)


# ==========================================
# НОВЫЙ БЛОК ЗАПУСКА С ЗАЩИТОЙ ОТ 429
# ==========================================
async def main():
    delay = 60
    while True:
        started = time.time()
        try:
            await client.start(os.environ["DISCORD_BOT_TOKEN"])
        except discord.HTTPException as e:
            if e.status == 429:
                # IP заблокирован Discord (часто у бесплатного Render): чем чаще долбим, тем дольше блок,
                # поэтому пауза растёт: 1, 2, 4, 8, 16, 30 минут
                print(f"⚠️ Discord ограничил запросы (429). Ждём {delay} секунд...", flush=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1800)
                continue
            print(f"⚠️ Ошибка HTTP: {e}", flush=True)
        except Exception as e:
            print(f"⚠️ Неизвестная ошибка: {e}", flush=True)
        if time.time() - started > 300:
            delay = 60          # бот проработал нормально, обнуляем паузу
        await asyncio.sleep(10)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
