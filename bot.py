#!/usr/bin/env python3
"""
The Division 2 — Event Telegram Bot
Команды: /start, /event
Данные: https://hi-dep.github.io/division2/data/event/index.json
Иконки: https://hi-dep.github.io/division2/img/brands|gears|weapons/
"""

import os
import re
import logging
import requests
from datetime import datetime, timezone, timedelta
from io import BytesIO
from PIL import Image, ImageDraw, ImageFont
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

# ── Настройки ─────────────────────────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise RuntimeError("Задай переменную окружения BOT_TOKEN")

BASE_URL   = "https://hi-dep.github.io/division2"
EVENT_URL  = f"{BASE_URL}/data/event/index.json"
ASSETS_URL = f"{BASE_URL}/data/asset_map.json"

# Время игры UTC+10. Ивент обновляется ~18:00 UTC+10 = 08:00 UTC.
GAME_TZ = timezone(timedelta(hours=10))

# ── Переводы на русский ───────────────────────────────────────────────────────
RU_WEAPONS = {
    "ar":      "Штурмовая винтовка",
    "lmg":     "Пулемёт (LMG)",
    "mmr":     "Снайперская винтовка",
    "pistol":  "Пистолет",
    "rifle":   "Винтовка",
    "shotgun": "Дробовик",
    "smg":     "Пистолет-пулемёт",
}
RU_GEAR = {
    "backpack":  "Рюкзак",
    "chest":     "Броня",
    "gloves":    "Перчатки",
    "holster":   "Кобура",
    "kneepads":  "Наколенники",
    "mask":      "Маска",
    "gearmod":   "Мод снаряж.",
    "skillmod":  "Мод умений",
}
RU_EVENTS = {
    "Escalation": "Эскалация",
}

# ── Логирование ───────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── Вспомогательные функции ───────────────────────────────────────────────────

def norm(s: str) -> str:
    """Нормализация имени → ключ ассет-карты (lowercase, только a-z0-9)."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def ru_name(s: str) -> str:
    """Русское название для типов оружия и слотов снаряжения; бренды без перевода."""
    k = norm(s)
    return RU_WEAPONS.get(k) or RU_GEAR.get(k) or s


def asset_url(name: str, amap: dict) -> str | None:
    """URL иконки по имени предмета из asset_map."""
    k = norm(name)
    for cat in ("brands", "gear_slots", "weapon_types"):
        path = amap.get(cat, {}).get(k)
        if path:
            return f"{BASE_URL}/{path}"
    return None


_icon_cache: dict[str, Image.Image | None] = {}


def get_icon(url: str, size: tuple[int, int] = (38, 38)) -> Image.Image | None:
    """Скачать и закэшировать иконку. Возвращает None при ошибке."""
    if url in _icon_cache:
        return _icon_cache[url]
    try:
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            img = Image.open(BytesIO(r.content)).convert("RGBA").resize(size, Image.LANCZOS)
            _icon_cache[url] = img
            return img
    except Exception as e:
        log.debug(f"Ошибка загрузки иконки {url}: {e}")
    _icon_cache[url] = None
    return None


def truncate(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> str:
    """Обрезать текст, если он не влезает в max_w пикселей."""
    if not hasattr(font, "getlength"):
        return text  # старый Pillow — не обрезаем
    while len(text) > 3 and font.getlength(text) > max_w:
        text = text[:-2] + "…"
    return text

# ── Данные ────────────────────────────────────────────────────────────────────

def fetch_data() -> tuple[dict | None, dict | None]:
    """Загрузить event/index.json и asset_map.json."""
    ts = int(datetime.now().timestamp() * 1000)
    try:
        ev_data   = requests.get(f"{EVENT_URL}?ts={ts}",    timeout=10).json()
        asset_map = requests.get(f"{ASSETS_URL}?ts={ts}",   timeout=10).json()
        return ev_data, asset_map
    except Exception as e:
        log.error(f"Ошибка загрузки данных: {e}")
        return None, None


def get_current_events(raw: dict) -> dict:
    """
    Из raw JSON выбрать текущую неделю и текущий день (игровое время UTC+10).
    Возвращает словарь {event_name: {...}}.
    """
    today = datetime.now(GAME_TZ).strftime("%Y-%m-%d")
    result = {}

    for ev_name, weeks in raw.items():
        # Найти самую свежую неделю <= today
        best_week = None
        for w in sorted(weeks, key=lambda x: x["week"]):
            if w["week"] <= today:
                best_week = w
        if not best_week:
            best_week = weeks[0] if weeks else None
        if not best_week:
            continue

        # Найти самый свежий день <= today
        days = sorted(best_week.get("target_loot_by_day", []), key=lambda d: d["day"])
        day_data = None
        for d in days:
            if d["day"] <= today:
                day_data = d
        if not day_data:
            day_data = days[0] if days else None
        if not day_data:
            continue

        result[ev_name] = {
            "week":         best_week["week"],
            "missions":     best_week.get("missions", []),
            "day":          day_data["day"],
            "loot":         day_data.get("target_loot", []),
            "gear_cache":   day_data.get("prototype_gear_cache", ""),
            "weapon_cache": day_data.get("prototype_weapon_cache", ""),
        }

    return result

# ── Генерация изображения ─────────────────────────────────────────────────────

# Размеры
W       = 900
PAD     = 22
ROW_H   = 54
ICON_SZ = (38, 38)

# Цвета
C = {
    "bg":       (11, 15, 22),
    "header":   (19, 25, 38),
    "section":  (24, 32, 47),
    "tbl_hdr":  (29, 39, 57),
    "odd":      (16, 21, 31),
    "even":     (20, 27, 40),
    "accent":   (255, 106,  0),
    "accent2":  (255, 150, 55),
    "pri":      (218, 225, 235),
    "sec":      (120, 140, 162),
    "divider":  (40, 53, 73),
}

# Позиции колонок в таблице
COL_NUM     = PAD + 10
COL_MISSION = PAD + 52
COL_LOOT    = PAD + 390   # иконка + текст лута

# Максимальная ширина колонок (для обрезки)
MAX_MISSION_W = COL_LOOT - COL_MISSION - 10
MAX_LOOT_W    = W - PAD - COL_LOOT - ICON_SZ[0] - 16


def load_fonts() -> dict:
    """Загрузить шрифты с поддержкой кириллицы."""
    regular = [
        # Windows
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/calibri.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        # Linux
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
        "DejaVuSans.ttf",
    ]
    bold = [
        # Windows
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/calibrib.ttf",
        "C:/Windows/Fonts/segoeuib.ttf",
        # Linux
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "DejaVuSans-Bold.ttf",
    ]

    def load(paths, size):
        for p in paths:
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
        return ImageFont.load_default()

    return {
        "title":   load(bold,    22),
        "section": load(bold,    15),
        "tbl_hdr": load(bold,    13),
        "normal":  load(regular, 15),
        "small":   load(regular, 12),
    }


def text_vcenter(draw: ImageDraw.Draw, text: str, x: int, row_y: int,
                 row_h: int, color: tuple, font) -> None:
    """Нарисовать текст с выравниванием по вертикальному центру строки."""
    try:
        bbox = font.getbbox(text)
        th = bbox[3] - bbox[1]
    except Exception:
        th = 16
    draw.text((x, row_y + (row_h - th) // 2), text, fill=color, font=font)


def make_image(events: dict, amap: dict) -> BytesIO:
    F = load_fonts()

    # Предзагрузка иконок
    icons: dict[str, Image.Image | None] = {}
    for ev in events.values():
        for item in ev["loot"] + [ev["gear_cache"], ev["weapon_cache"]]:
            if item and item not in icons:
                u = asset_url(item, amap)
                icons[item] = get_icon(u, ICON_SZ) if u else None

    # Расчёт высоты изображения
    H = PAD + 60   # header
    for ev in events.values():
        H += 34     # event name
        H += 28     # week info
        H += 12     # gap
        H += 38     # "Целевой лут" bar
        H += 36     # table header
        H += len(ev["missions"]) * ROW_H
        H += 18     # gap
        H += 38     # "Поставщик" bar
        H += 36     # table header
        H += 2 * ROW_H
        H += 34     # gap
    H += 36         # footer

    img  = Image.new("RGB", (W, H), C["bg"])
    draw = ImageDraw.Draw(img)

    def rr(xy, r, fill, outline=None):
        draw.rounded_rectangle(xy, radius=r, fill=fill, outline=outline)

    y = 0

    # ── Шапка ─────────────────────────────────────────────────────────────────
    draw.rectangle([0, 0, W, 56], fill=C["header"])
    draw.rectangle([0, 54, W, 57], fill=C["accent"])
    draw.text((PAD, 15), "THE DIVISION 2", fill=C["accent"],  font=F["title"])
    draw.text((PAD + 222, 18), "Ежедневный ивент",            fill=C["sec"],    font=F["normal"])
    y = 68

    for ev_name, ev in events.items():
        missions     = ev["missions"]
        loot_list    = ev["loot"]
        ru_ev        = RU_EVENTS.get(ev_name, ev_name)

        # Название ивента
        draw.text((PAD, y), f"◆  {ev_name}  —  {ru_ev}", fill=C["accent2"], font=F["section"])
        y += 28
        draw.text((PAD, y),
                  f"Неделя: {ev['week']}     •     Дата лута: {ev['day']}",
                  fill=C["sec"], font=F["small"])
        y += 28

        # ── Целевой лут ───────────────────────────────────────────────────────
        y += 6
        rr([PAD, y, W - PAD, y + 34], 6, C["section"])
        draw.text((PAD + 14, y + 10), "ЦЕЛЕВОЙ ЛУТ", fill=C["accent"], font=F["section"])
        y += 38

        # Заголовок таблицы
        draw.rectangle([PAD, y, W - PAD, y + 34], fill=C["tbl_hdr"])
        draw.text((COL_NUM,     y + 11), "#",         fill=C["sec"], font=F["tbl_hdr"])
        draw.text((COL_MISSION, y + 11), "МИССИЯ",    fill=C["sec"], font=F["tbl_hdr"])
        draw.text((COL_LOOT,    y + 11), "ПРЕДМЕТ",   fill=C["sec"], font=F["tbl_hdr"])
        y += 36

        for i, (mission, loot) in enumerate(zip(missions, loot_list)):
            bg = C["odd"] if i % 2 == 0 else C["even"]
            draw.rectangle([PAD, y, W - PAD, y + ROW_H - 1], fill=bg)

            # Номер строки
            text_vcenter(draw, str(i + 1), COL_NUM, y, ROW_H, C["sec"], F["normal"])

            # Название миссии (с обрезкой)
            m_text = truncate(mission, F["normal"], MAX_MISSION_W)
            text_vcenter(draw, m_text, COL_MISSION, y, ROW_H, C["pri"], F["normal"])

            # Иконка предмета
            ix = COL_LOOT
            ic = icons.get(loot)
            if ic:
                img.paste(ic, (ix, y + (ROW_H - ICON_SZ[1]) // 2), ic)
                ix += ICON_SZ[0] + 10

            # Название предмета
            l_text = truncate(ru_name(loot), F["normal"], MAX_LOOT_W)
            text_vcenter(draw, l_text, ix, y, ROW_H, C["pri"], F["normal"])
            y += ROW_H

        y += 18

        # ── Поставщик реквизиции ──────────────────────────────────────────────
        rr([PAD, y, W - PAD, y + 34], 6, C["section"])
        draw.text((PAD + 14, y + 10), "ПОСТАВЩИК РЕКВИЗИЦИИ", fill=C["accent"], font=F["section"])
        y += 38

        draw.rectangle([PAD, y, W - PAD, y + 34], fill=C["tbl_hdr"])
        draw.text((COL_NUM,     y + 11), "#",       fill=C["sec"], font=F["tbl_hdr"])
        draw.text((COL_MISSION, y + 11), "КЭШ",     fill=C["sec"], font=F["tbl_hdr"])
        draw.text((COL_LOOT,    y + 11), "ПРЕДМЕТ", fill=C["sec"], font=F["tbl_hdr"])
        y += 36

        vendor_rows = [
            ("Прототип снаряжения", ev["gear_cache"]),
            ("Прототип оружия",     ev["weapon_cache"]),
        ]
        for i, (type_ru, item) in enumerate(vendor_rows):
            bg = C["odd"] if i % 2 == 0 else C["even"]
            draw.rectangle([PAD, y, W - PAD, y + ROW_H - 1], fill=bg)

            text_vcenter(draw, str(i + 1), COL_NUM, y, ROW_H, C["sec"], F["normal"])
            text_vcenter(draw, type_ru,    COL_MISSION, y, ROW_H, C["pri"], F["normal"])

            ix = COL_LOOT
            ic = icons.get(item)
            if ic:
                img.paste(ic, (ix, y + (ROW_H - ICON_SZ[1]) // 2), ic)
                ix += ICON_SZ[0] + 10

            i_text = truncate(ru_name(item), F["normal"], MAX_LOOT_W)
            text_vcenter(draw, i_text, ix, y, ROW_H, C["pri"], F["normal"])
            y += ROW_H

        y += 34

    # ── Подвал ────────────────────────────────────────────────────────────────
    draw.line([PAD, y, W - PAD, y], fill=C["divider"], width=1)
    draw.text(
        (PAD, y + 10),
        "hi-dep.github.io/division2  •  Обновление данных: ежедневно в 08:00 UTC",
        fill=C["sec"],
        font=F["small"],
    )

    buf = BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf

# ── Обработчики команд бота ───────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 Привет! Я отслеживаю ивенты в *The Division 2*.\n\n"
        "📋 Доступные команды:\n"
        "/event — текущий ивент, целевой лут и прототипы",
        parse_mode="Markdown",
    )


async def cmd_event(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    msg = await update.message.reply_text("⏳ Загружаю данные ивента...")

    raw, amap = fetch_data()
    if not raw or not amap:
        await msg.edit_text("❌ Не удалось загрузить данные. Попробуйте позже.")
        return

    events = get_current_events(raw)
    if not events:
        await msg.edit_text("ℹ️ Данные о текущем ивенте не найдены.")
        return

    await msg.edit_text("🎨 Генерирую изображение...")
    try:
        buf = make_image(events, amap)
        await update.message.reply_photo(
            photo=buf,
            caption="🎯 *The Division 2* — Текущий ивент",
            parse_mode="Markdown",
        )
        await msg.delete()
    except Exception as e:
        log.exception("Ошибка генерации изображения")
        await msg.edit_text(f"❌ Ошибка генерации изображения:\n`{e}`", parse_mode="Markdown")

# ── Запуск ────────────────────────────────────────────────────────────────────

def main() -> None:
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("event", cmd_event))

    log.info("Бот запущен. Ожидаю команды...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
