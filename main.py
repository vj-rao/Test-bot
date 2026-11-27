import asyncio
from io import BytesIO
import logging
import os
import random
import sqlite3
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from PIL import Image, ImageDraw, ImageFont

from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "roulette.sqlite3")
ELIMINATION_OPTIONS = (1, 2, 3, 5, 10)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("roulette")


def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with db_connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'registration',
                eliminate_count INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                finished_at TEXT
            );

            CREATE TABLE IF NOT EXISTS game_players (
                game_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                joined_at TEXT NOT NULL,
                alive INTEGER NOT NULL DEFAULT 1,
                place INTEGER,
                PRIMARY KEY (game_id, user_id),
                FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS player_stats (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                games_played INTEGER NOT NULL DEFAULT 0,
                wins INTEGER NOT NULL DEFAULT 0,
                eliminations INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id)
            );
            """
        )


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def active_game(conn, chat_id):
    return conn.execute(
        "SELECT * FROM games WHERE chat_id=? AND status IN ('registration','playing') "
        "ORDER BY id DESC LIMIT 1",
        (chat_id,),
    ).fetchone()


def get_players(conn, game_id, alive_only=False):
    sql = "SELECT * FROM game_players WHERE game_id=?"
    if alive_only:
        sql += " AND alive=1"
    sql += " ORDER BY joined_at, user_id"
    return conn.execute(sql, (game_id,)).fetchall()


def display_name(player):
    name = escape(player["full_name"])
    if player["username"]:
        return f"{name} (@{escape(player['username'])})"
    return name


def game_keyboard(game_id, status):
    if status == "registration":
        return InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="🙋 Зарегистрироваться", callback_data=f"rj:{game_id}"),
                InlineKeyboardButton(text="⚙️ Настройки", callback_data=f"rs:{game_id}"),
            ],
            [
                InlineKeyboardButton(text="🔀 Перемешать", callback_data=f"rm:{game_id}"),
                InlineKeyboardButton(text="▶️ Начать игру", callback_data=f"rb:{game_id}"),
            ],
            [InlineKeyboardButton(text="❌ Отказаться от игры", callback_data=f"ru:{game_id}")],
            [InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")],
        ])
    if status == "playing":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎯 Провести раунд", callback_data=f"rr:{game_id}")],
            [InlineKeyboardButton(text="🔀 Перемешать выживших", callback_data=f"rm:{game_id}")],
            [InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")],
        ])
    return None


def game_text(conn, game):
    players = get_players(conn, game["id"], alive_only=(game["status"] == "playing"))
    all_players = get_players(conn, game["id"])
    if game["status"] == "registration":
        title = f"🎲 <b>Рулетка на выбывание — игра #{game['id']}</b>\n"
        title += f"Участников: <b>{len(all_players)}</b>\n"
        title += f"За раунд выбывает: <b>{game['eliminate_count']}</b>\n\n"
        title += "Нажмите «Зарегистрироваться», чтобы участвовать."
    else:
        title = f"🎲 <b>Игра #{game['id']} — идёт игра</b>\n"
        title += f"Осталось игроков: <b>{len(players)}</b>\n"
        title += f"За раунд выбывает: <b>{game['eliminate_count']}</b>\n\n"
    if players:
        title += "\n".join(f"• {display_name(p)}" for p in players)
    else:
        title += "\nПока никого нет."
    return title


async def is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


async def require_admin_message(message: Message, bot: Bot) -> bool:
    if not message.from_user or not await is_admin(bot, message.chat.id, message.from_user.id):
        await message.answer("Эту команду может выполнять только администратор группы.")
        return False
    return True


async def refresh_game_message(bot: Bot, message: Message, game_id: int):
    with db_connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        if not game:
            return
        text = game_text(conn, game)
        markup = game_keyboard(game_id, game["status"])
    try:
        await message.edit_text(text, reply_markup=markup)
    except Exception as exc:
        # A callback may refer to an older message; send a fresh status instead.
        log.info("Could not edit game message: %s", exc)


async def start_game(bot: Bot, message: Message, game_id: int):
    with db_connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        if not game or game["status"] != "registration":
            await message.answer("Эта игра уже не находится на этапе регистрации.")
            return
        players = get_players(conn, game_id)
        if len(players) < 2:
            await message.answer("Для начала игры нужно минимум 2 участника.")
            return
        conn.execute("UPDATE games SET status='playing' WHERE id=?", (game_id,))
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        random.shuffle(players)
        text = game_text(conn, game)
    await message.answer("🚦 <b>Игра началась!</b>\n\n" + text,
                         reply_markup=game_keyboard(game_id, "playing"))


async def finish_game(bot: Bot, chat_id: int, game_id: int, winner):
    with db_connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        players = get_players(conn, game_id)
        for p in players:
            conn.execute(
                """
                INSERT INTO player_stats(chat_id,user_id,username,full_name,games_played,wins,eliminations)
                VALUES(?,?,?,?,1,?,?)
                ON CONFLICT(chat_id,user_id) DO UPDATE SET
                    username=excluded.username,
                    full_name=excluded.full_name,
                    games_played=player_stats.games_played+1,
                    wins=player_stats.wins+excluded.wins,
                    eliminations=player_stats.eliminations+excluded.eliminations
                """,
                (chat_id, p["user_id"], p["username"], p["full_name"],
                 1 if p["user_id"] == winner["user_id"] else 0,
                 0 if p["alive"] else 1),
            )
        conn.execute(
            "UPDATE games SET status='finished', finished_at=? WHERE id=?",
            (now_iso(), game_id),
        )
    await bot.send_message(
        chat_id,
        f"🏆 <b>Игра #{game_id} завершена!</b>\nПобедитель: {display_name(winner)}",
    )


async def on_start(message: Message):
    await message.answer(
        "Привет! Я бот «Рулетка на выбывание».\n"
        "Команды: /roulette, /stats, /leaders, /history, /cancelroulette, /help"
    )


async def cmd_help(message: Message):
    await message.answer(
        "<b>Команды бота</b>\n"
        "/roulette — создать игру в группе (администратор)\n"
        "/stats — ваша статистика в этой группе\n"
        "/leaders — таблица лидеров\n"
        "/history — последние завершённые игры\n"
        "/cancelroulette — отменить текущую игру (администратор)\n\n"
        "Настройка количества выбывающих доступна кнопкой «Настройки» во время регистрации."
    )


async def cmd_roulette(message: Message, bot: Bot):
    if message.chat.type == "private":
        await message.answer("Добавьте меня в группу и используйте /roulette там.")
        return
    if not await require_admin_message(message, bot):
        return
    with db_connect() as conn:
        existing = active_game(conn, message.chat.id)
        if existing:
            await message.answer("В этой группе уже есть активная игра.")
            return
        cur = conn.execute(
            "INSERT INTO games(chat_id,status,eliminate_count,created_at) VALUES(?,?,?,?)",
            (message.chat.id, "registration", 1, now_iso()),
        )
        game_id = cur.lastrowid
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        text = game_text(conn, game)
    await message.answer(text, reply_markup=game_keyboard(game_id, "registration"))


async def cmd_cancel(message: Message, bot: Bot):
    if message.chat.type == "private":
        await message.answer("Эта команда работает в группе.")
        return
    if not await require_admin_message(message, bot):
        return
    with db_connect() as conn:
        game = active_game(conn, message.chat.id)
        if not game:
            await message.answer("Активной игры нет.")
            return
        conn.execute("UPDATE games SET status='cancelled', finished_at=? WHERE id=?",
                     (now_iso(), game["id"]))
    await message.answer(f"Игра #{game['id']} отменена.")


async def cmd_stats(message: Message):
    if not message.from_user:
        return
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM player_stats WHERE chat_id=? AND user_id=?",
            (message.chat.id, message.from_user.id),
        ).fetchone()
    if not row:
        await message.answer("У вас пока нет статистики в этой группе.")
        return
    await message.answer(
        f"📊 <b>Ваша статистика</b>\n"
        f"Игр: {row['games_played']}\nПобед: {row['wins']}\n"
        f"Выбываний: {row['eliminations']}"
    )


async def cmd_leaders(message: Message):
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT * FROM player_stats WHERE chat_id=? "
            "ORDER BY wins DESC, games_played DESC, eliminations ASC LIMIT 10",
            (message.chat.id,),
        ).fetchall()
    if not rows:
        await message.answer("Таблица лидеров пока пуста.")
        return
    lines = ["🏆 <b>Таблица лидеров</b>"]
    for i, p in enumerate(rows, 1):
        lines.append(f"{i}. {display_name(p)} — побед: <b>{p['wins']}</b>, игр: {p['games_played']}")
    await message.answer("\n".join(lines))


async def cmd_history(message: Message):
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id,created_at,finished_at FROM games WHERE chat_id=? AND status='finished' "
            "ORDER BY id DESC LIMIT 10",
            (message.chat.id,),
        ).fetchall()
    if not rows:
        await message.answer("Завершённых игр пока нет.")
        return
    lines = ["📚 <b>Последние завершённые игры</b>"]
    for g in rows:
        lines.append(f"Игра #{g['id']} — {g['finished_at'] or g['created_at']}")
    await message.answer("\n".join(lines))


def make_wheel_gif(players, selected_user_id):
    """Создаёт GIF колеса с именами; выбранное имя останавливается у указателя сверху."""
    size = 560
    center = size // 2
    radius = 205
    frames = []
    names = [p["full_name"][:20] for p in players]
    if not names:
        names = ["Участник"]
    selected_index = next((i for i, p in enumerate(players)
                           if p["user_id"] == selected_user_id), 0)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 15)
        small_font = ImageFont.truetype("DejaVuSans.ttf", 13)
    except OSError:
        font = ImageFont.load_default()
        small_font = font

    # Плавное замедление: много оборотов в начале и точная остановка на выбранном игроке.
    final_rotation = (2 * 3.141592653589793 * selected_index / len(names))
    frame_count = 36
    for frame_no in range(frame_count):
        progress = frame_no / (frame_count - 1)
        eased = 1 - (1 - progress) ** 3
        rotation = -eased * (2 * 3.141592653589793 * 5) - final_rotation * eased
        image = Image.new("RGB", (size, size), "#151b2b")
        draw = ImageDraw.Draw(image)
        draw.ellipse((center-radius, center-radius, center+radius, center+radius),
                     fill="#253653", outline="#f5c451", width=7)
        count = len(names)
        for i, name in enumerate(names):
            angle = -3.141592653589793 / 2 + 2 * 3.141592653589793 * i / count + rotation
            x = center + int((radius - 62) * __import__("math").cos(angle))
            y = center + int((radius - 62) * __import__("math").sin(angle))
            box = draw.textbbox((0, 0), name, font=small_font)
            tw, th = box[2] - box[0], box[3] - box[1]
            draw.rounded_rectangle((x-tw//2-7, y-th//2-6, x+tw//2+7, y+th//2+6),
                                   radius=8, fill="#344b70", outline="#91a9cc", width=1)
            draw.text((x-tw//2, y-th//2), name, font=small_font, fill="white")
        draw.ellipse((center-53, center-53, center+53, center+53),
                     fill="#f5c451", outline="white", width=4)
        label = "РУЛЕТКА"
        box = draw.textbbox((0, 0), label, font=font)
        draw.text((center-(box[2]-box[0])/2, center-(box[3]-box[1])/2),
                  label, font=font, fill="#172033")
        # Указатель на выбранного участника
        draw.polygon([(center, 8), (center-18, 42), (center+18, 42)], fill="#ff5b5b")
        frames.append(image)

    output = BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:],
                   duration=75, loop=1, optimize=True)
    output.seek(0)
    return output.getvalue()


async def callback_router(callback: CallbackQuery, bot: Bot):
    if not callback.data or not callback.message or not callback.from_user:
        await callback.answer()
        return
    try:
        parts = callback.data.split(":")
        action = parts[0]
        game_id = int(parts[1])
    except (ValueError, TypeError, IndexError):
        await callback.answer("Некорректное действие.", show_alert=True)
        return

    with db_connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        if not game:
            await callback.answer("Игра не найдена.", show_alert=True)
            return
        chat_id = game["chat_id"]

        if action == "rj":
            if game["status"] != "registration":
                await callback.answer("Регистрация уже закрыта.", show_alert=True)
                return
            user = callback.from_user
            conn.execute(
                "INSERT OR IGNORE INTO game_players(game_id,user_id,username,full_name,joined_at) "
                "VALUES(?,?,?,?,?)",
                (game_id, user.id, user.username, user.full_name, now_iso()),
            )
            added = conn.execute("SELECT changes()").fetchone()[0] == 1
            count = conn.execute("SELECT COUNT(*) FROM game_players WHERE game_id=?", (game_id,)).fetchone()[0]
            await callback.answer("Вы зарегистрированы!" if added else "Вы уже участвуете.")
            await refresh_game_message(bot, callback.message, game_id)
            return

    if action == "ru":
        if game["status"] != "registration":
            await callback.answer("Отказаться можно только до начала игры.", show_alert=True)
            return
        with db_connect() as conn:
            cur = conn.execute("DELETE FROM game_players WHERE game_id=? AND user_id=?",
                               (game_id, callback.from_user.id))
            removed = cur.rowcount > 0
        await callback.answer("Вы отказались от участия." if removed else "Вы не зарегистрированы.")
        await refresh_game_message(bot, callback.message, game_id)
        return

    # All management actions require a group administrator.
    if not await is_admin(bot, chat_id, callback.from_user.id):
        await callback.answer("Только администратор может это сделать.", show_alert=True)
        return

    if action == "rs":
        buttons = [[InlineKeyboardButton(text=f"{n} игрок(ов)", callback_data=f"re:{game_id}:{n}")]
                   for n in ELIMINATION_OPTIONS]
        await callback.message.answer(
            "Сколько игроков должно выбывать за один раунд?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
        await callback.answer()
        return

    if action == "re":
        try:
            _, _, amount = callback.data.split(":")
            amount = int(amount)
        except ValueError:
            await callback.answer("Неверное значение.", show_alert=True)
            return
        if amount not in ELIMINATION_OPTIONS:
            await callback.answer("Недопустимое количество.", show_alert=True)
            return
        with db_connect() as conn:
            conn.execute("UPDATE games SET eliminate_count=? WHERE id=? AND status='registration'",
                         (amount, game_id))
        await callback.answer(f"За раунд будет выбывать: {amount}")
        await refresh_game_message(bot, callback.message, game_id)
        return

    if action == "rm":
        with db_connect() as conn:
            players = get_players(conn, game_id, alive_only=(game["status"] == "playing"))
            random.shuffle(players)
            # Persist the new order by rewriting joined_at with a stable randomized sequence.
            for idx, p in enumerate(players):
                conn.execute("UPDATE game_players SET joined_at=? WHERE game_id=? AND user_id=?",
                             (f"{now_iso()}-{idx:04d}", game_id, p["user_id"]))
        await callback.answer("Порядок перемешан!")
        await refresh_game_message(bot, callback.message, game_id)
        return

    if action == "rb":
        if game["status"] != "registration":
            await callback.answer("Игра уже запущена или завершена.", show_alert=True)
            return
        await callback.answer("Запускаю игру!")
        await start_game(bot, callback.message, game_id)
        await refresh_game_message(bot, callback.message, game_id)
        return

    if action == "rr":
        if game["status"] != "playing":
            await callback.answer("Игра сейчас не идёт.", show_alert=True)
            return
        with db_connect() as conn:
            current = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
            alive = get_players(conn, game_id, alive_only=True)
        if len(alive) <= 1:
            winner = alive[0] if alive else None
            if winner:
                await callback.answer("Определяем победителя!")
                await finish_game(bot, chat_id, game_id, winner)
                await refresh_game_message(bot, callback.message, game_id)
            else:
                await callback.answer("Нет участников.", show_alert=True)
            return

        eliminate = min(current["eliminate_count"], len(alive) - 1)
        losers = random.sample(alive, eliminate)
        await callback.answer("Запускаю колесо!")
        remaining_for_wheel = list(alive)
        for loser in losers:
            try:
                gif_bytes = make_wheel_gif(remaining_for_wheel, loser["user_id"])
                await callback.message.answer_animation(
                    BufferedInputFile(gif_bytes, filename="roulette_wheel.gif"),
                    caption=f"🎯 Колесо остановилось! Выбывает: {display_name(loser)}"
                )
            except Exception as exc:
                log.exception("Не удалось отправить анимацию колеса: %s", exc)
                await callback.message.answer(f"🎯 Выбывает: {display_name(loser)}")
            remaining_for_wheel = [p for p in remaining_for_wheel
                                   if p["user_id"] != loser["user_id"]]

        with db_connect() as conn:
            for loser in losers:
                conn.execute("UPDATE game_players SET alive=0 WHERE game_id=? AND user_id=?",
                             (game_id, loser["user_id"]))
            remaining = get_players(conn, game_id, alive_only=True)
            random.shuffle(remaining)
            for idx, player in enumerate(remaining):
                conn.execute("UPDATE game_players SET joined_at=? WHERE game_id=? AND user_id=?",
                             (f"{now_iso()}-{idx:04d}", game_id, player["user_id"]))
            winner = remaining[0] if len(remaining) == 1 else None
        if winner:
            await finish_game(bot, chat_id, game_id, winner)
        else:
            await callback.message.answer(
                f"🎯 <b>Раунд завершён!</b>\nВыбыли: {', '.join(escape(p['full_name']) for p in losers)}"
                f"\n\nОсталось участников: {len(remaining)}"
            )
        await refresh_game_message(bot, callback.message, game_id)
        return

    if action == "rc":
        with db_connect() as conn:
            conn.execute("UPDATE games SET status='cancelled', finished_at=? "
                         "WHERE id=? AND status IN ('registration','playing')",
                         (now_iso(), game_id))
        await callback.answer("Игра отменена.")
        try:
            await callback.message.edit_text(f"❌ Игра #{game_id} отменена администратором.")
        except Exception:
            await callback.message.answer(f"❌ Игра #{game_id} отменена администратором.")
        return

    await callback.answer("Неизвестное действие.", show_alert=True)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN. Укажите токен через переменную окружения.")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    dp.message.register(on_start, CommandStart())
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_roulette, Command("roulette"))
    dp.message.register(cmd_cancel, Command("cancelroulette"))
    dp.message.register(cmd_stats, Command("stats"))
    dp.message.register(cmd_leaders, Command("leaders"))
    dp.message.register(cmd_history, Command("history"))
    dp.callback_query.register(callback_router, F.data.startswith(("rj:", "ru:", "rs:", "re:", "rm:", "rb:", "rr:", "rc:")))

    await bot.set_my_commands([
        BotCommand(command="roulette", description="Создать игру (администратор)"),
        BotCommand(command="stats", description="Моя статистика"),
        BotCommand(command="leaders", description="Таблица лидеров"),
        BotCommand(command="history", description="Последние игры"),
        BotCommand(command="cancelroulette", description="Отменить игру (администратор)"),
        BotCommand(command="help", description="Помощь"),
    ])

    log.info("Бот запускается. Polling активен.")
    try:
        # Один единственный polling-процесс; никаких потоков и повторного запуска dispatcher.
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
