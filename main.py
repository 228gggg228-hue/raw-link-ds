import os
import staypresent

# Простой веб-ответ, чтобы Render видел, что сервис жив
staypresent.web.json({"status": "running", "service": "raw-link-ds"})

# Страница-переходник: ссылка в Discord (https) → профиль Roblox в мобильном приложении (roblox://).
# Файл лежит в отдельной папке web/, потому что staypresent раздаёт всё содержимое папки страницы.
try:
    staypresent.web.html(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "open.html"),
        path="/open",
    )
except Exception as e:
    # Бот всё равно запустится; ссылки на друзей тогда будут вести на сайт Roblox
    print("web: страница /open не подключена:", repr(e), flush=True)

# Запускаем бота из bot.py на порту, который выдаёт Render
staypresent.run(
    "bot.py",
    port=int(os.getenv("PORT", 8080))
)
