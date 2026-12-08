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
from turan_wheel import make_wheel_gif
from emoji_games import router as emoji_router, init_emoji_db, GAMES as EMOJI_GAMES
from turan_admin import (
    router as admin_router, init_admin_db, handle_start_payload,
    get_public_blurb, get_custom_text, take_game_joke, get_eliminate_count,
)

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
            CREATE TABLE IF NOT EXISTS jokes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS joke_usage (
                game_id INTEGER NOT NULL, joke_id INTEGER NOT NULL, PRIMARY KEY(game_id,joke_id)
            );
            CREATE TABLE IF NOT EXISTS game_winner_preset (
                game_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bingo_games (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, status TEXT NOT NULL,
                registration_message_id INTEGER, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bingo_players (
                game_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT, full_name TEXT NOT NULL,
                numbers TEXT NOT NULL, joined_at TEXT NOT NULL, PRIMARY KEY(game_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS bingo_draws (
                game_id INTEGER NOT NULL, number INTEGER NOT NULL, draw_order INTEGER NOT NULL,
                PRIMARY KEY(game_id,number)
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
        text = game_text(conn, game)
    public_text = get_public_blurb(game["chat_id"], "roulette")
    if public_text:
        text += "\n\n" + public_text
    await message.answer("🚦 <b>Игра началась!</b>\n\n" + text,
                         reply_markup=game_keyboard(game_id, "playing"))

async def finish_game(bot: Bot, chat_id: int, game_id: int, winner):
    with db_connect() as conn:
        players = get_players(conn, game_id)
        for player in players:
            conn.execute(
                """INSERT INTO player_stats(chat_id,user_id,username,full_name,games_played,wins,eliminations)
                   VALUES(?,?,?,?,1,?,?)
                   ON CONFLICT(chat_id,user_id) DO UPDATE SET
                     username=excluded.username, full_name=excluded.full_name,
                     games_played=player_stats.games_played+1,
                     wins=player_stats.wins+excluded.wins,
                     eliminations=player_stats.eliminations+excluded.eliminations""",
                (chat_id, player["user_id"], player["username"], player["full_name"],
                 1 if player["user_id"] == winner["user_id"] else 0,
                 0 if player["alive"] else 1),
            )
        conn.execute("UPDATE games SET status='finished', finished_at=? WHERE id=?", (now_iso(), game_id))
        conn.execute("DELETE FROM game_winner_preset WHERE game_id=?", (game_id,))
    winner_text = get_custom_text(chat_id, "roulette", "winner_text")
    suffix = f"\n{escape(winner_text)}" if winner_text else ""
    await bot.send_message(chat_id, f"🏆 <b>Игра #{game_id} завершена!</b>\nПобедитель: {display_name(winner)}{suffix}")

async def on_start(message: Message, bot: Bot):
    payload = (message.text or "").partition(" ")[2].strip()
    if payload and await handle_start_payload(message, bot, payload):
        return
    await message.answer(
        "Привет! Я бот «Рулетка на выбывание».\n"
        "Для администрирования группы используйте /panel в группе.\n"
        "Для создания игры используйте /game.\nКоманды: /game, /check, /re, /stats, /leaders, /history, /cancelgame, /panel, /help"
    )


async def cmd_help(message: Message):
    await message.answer(
        "<b>Команды бота</b>\n"
        "/roulette — создать игру в группе (администратор)\n"
        "/stats — ваша статистика в этой группе\n"
        "/leaders — таблица лидеров\n"
        "/history — последние завершённые игры\n"
        "/cancelgame — отменить текущую игру (администратор)\n"
        "/panel — открыть личную панель управления TURAN (администратор)\n\n"
        "Настройка количества выбывающих доступна кнопкой «Настройки» во время регистрации.\nНовые игры с Telegram Dice: /emoji. Бинго: /bingo, /check, /re. Управление шутками: /jokeadd, /jokes, /jokedelete."
    )


async def cmd_game(message: Message, bot: Bot):
    """Unified game creation entry point."""
    if message.chat.type == "private":
        await message.answer("Откройте группу и используйте /game для создания игры.")
        return
    if not await require_admin_message(message, bot):
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎡 Русская рулетка", callback_data="newgame:roulette")],
        [InlineKeyboardButton(text="🎱 Бинго", callback_data="newgame:bingo")],
        [InlineKeyboardButton(text="🎮 Игра с эмодзи", callback_data="newgame:emoji")],
    ])
    await message.answer("🎮 <b>TURAN — создание игры</b>\nВыберите режим:", reply_markup=keyboard)


async def create_game_callback(callback: CallbackQuery, bot: Bot):
    if not callback.message or not callback.from_user:
        await callback.answer()
        return
    if not await is_admin(bot, callback.message.chat.id, callback.from_user.id):
        await callback.answer("Создавать игры может только администратор.", show_alert=True)
        return
    game_type = (callback.data or "").partition(":")[2]
    chat_id = callback.message.chat.id

    if game_type == "emoji":
        rows = [
            [InlineKeyboardButton(text=f"{v[0]} {v[1]}", callback_data=f"eg:new:{key}")]
            for key, v in EMOJI_GAMES.items()
        ]
        await callback.message.answer(
            "🎮 <b>TURAN — выберите игру с эмодзи</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        await callback.answer("Выберите режим.")
        return

    if game_type == "roulette":
        with db_connect() as conn:
            if active_game(conn, chat_id):
                await callback.answer("В группе уже есть активная рулетка.", show_alert=True)
                return
            cur = conn.execute(
                "INSERT INTO games(chat_id,status,eliminate_count,created_at) VALUES(?,?,?,?)",
                (chat_id, "registration", get_eliminate_count(chat_id), now_iso()),
            )
            game_id = cur.lastrowid
            game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
            text = game_text(conn, game)
        public_text = get_public_blurb(chat_id, "roulette")
        if public_text:
            text += "\n\n" + public_text
        await callback.message.answer(text, reply_markup=game_keyboard(game_id, "registration"))
        await callback.answer("Рулетка создана.")
        return

    if game_type == "bingo":
        with db_connect() as conn:
            if bingo_active(conn, chat_id):
                await callback.answer("В группе уже есть активное Бинго.", show_alert=True)
                return
            cur = conn.execute(
                "INSERT INTO bingo_games(chat_id,status,created_at) VALUES(?,?,?)",
                (chat_id, "registration", now_iso()),
            )
            game_id = cur.lastrowid
            game = conn.execute("SELECT * FROM bingo_games WHERE id=?", (game_id,)).fetchone()
            text = bingo_status(conn, game)
        public_text = get_public_blurb(chat_id, "bingo")
        if public_text:
            text += "\n\n" + public_text
        posted = await callback.message.answer(text, reply_markup=bingo_keyboard(game_id, "registration"))
        with db_connect() as conn:
            conn.execute("UPDATE bingo_games SET registration_message_id=? WHERE id=?",
                         (posted.message_id, game_id))
        await callback.answer("Бинго создано.")
        return

    await callback.answer("Неизвестный режим игры.", show_alert=True)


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
            (message.chat.id, "registration", get_eliminate_count(message.chat.id), now_iso()),
        )
        game_id = cur.lastrowid
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        text = game_text(conn, game)
    public_text = get_public_blurb(message.chat.id, "roulette")
    if public_text:
        text += "\n\n" + public_text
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
        conn.execute("DELETE FROM game_winner_preset WHERE game_id=?", (game["id"],))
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


def bingo_active(conn, chat_id):
    return conn.execute("SELECT * FROM bingo_games WHERE chat_id=? AND status IN ('registration','playing') ORDER BY id DESC LIMIT 1", (chat_id,)).fetchone()

def bingo_keyboard(game_id, status):
    rows = []
    if status == "registration":
        rows = [[InlineKeyboardButton(text="📝 Регистрация Бинго", callback_data=f"bgj:{game_id}")],
                [InlineKeyboardButton(text="▶️ Начать Бинго", callback_data=f"bgs:{game_id}")],
                [InlineKeyboardButton(text="❌ Отменить", callback_data=f"bgc:{game_id}")]]
    elif status == "playing":
        rows = [[InlineKeyboardButton(text="🎲 Следующее число", callback_data=f"bgn:{game_id}")],
                [InlineKeyboardButton(text="❌ Завершить", callback_data=f"bgc:{game_id}")]]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

def bingo_status(conn, game):
    players=conn.execute("SELECT * FROM bingo_players WHERE game_id=? ORDER BY joined_at", (game["id"],)).fetchall()
    drawn=[r["number"] for r in conn.execute("SELECT number FROM bingo_draws WHERE game_id=? ORDER BY draw_order",(game["id"],)).fetchall()]
    txt=f"🎱 <b>Бинго #{game['id']}</b> — {'регистрация' if game['status']=='registration' else 'игра'}\n"
    txt+=f"Участников: {len(players)}\nВыпало: {len(drawn)} из 100\n"
    if drawn: txt+="\nВыпавшие числа: "+", ".join(map(str,drawn))
    txt+="\n\nОтправьте ответом на это сообщение 5 уникальных чисел от 1 до 100."
    return txt

def parse_numbers(text):
    import re
    text=re.sub(r'@\\S+', '', text or '')
    vals=[int(x) for x in re.findall(r'(?<![\\w])\\d{1,3}(?![\\w])',text)]
    vals=[int(x) for x in re.findall(r'(?<![\w])\d{1,3}(?![\w])',text)]
    if len(vals)!=5 or any(x<1 or x>100 for x in vals) or len(set(vals))!=5:
        return None
    return vals

async def cmd_bingo(message: Message, bot: Bot):
    if message.chat.type=="private":
        await message.answer("Используйте /bingo в группе.")
        return
    if not await require_admin_message(message,bot): return
    with db_connect() as conn:
        if bingo_active(conn,message.chat.id):
            await message.answer("В этой группе уже идёт или регистрируется Бинго.")
            return
        cur=conn.execute("INSERT INTO bingo_games(chat_id,status,created_at) VALUES(?,?,?)",(message.chat.id,"registration",now_iso()))
        gid=cur.lastrowid
        game=conn.execute("SELECT * FROM bingo_games WHERE id=?",(gid,)).fetchone()
        text=bingo_status(conn,game)
    public_text = get_public_blurb(message.chat.id, "bingo")
    if public_text:
        text += "\n\n" + public_text
    m=await message.answer(text,reply_markup=bingo_keyboard(gid,"registration"))
    with db_connect() as conn: conn.execute("UPDATE bingo_games SET registration_message_id=? WHERE id=?",(m.message_id,gid))

async def cmd_grant(message: Message, bot: Bot):
    if not await require_admin_message(message,bot): return
    if not message.reply_to_message or not message.reply_to_message.from_user:
        await message.answer("Ответьте на сообщение игрока командой /grant 1 2 3 4 5 6."); return
    vals=[int(x) for x in (message.text or "").partition(" ")[2].split() if x.isdigit()]
    if len(vals)!=6 or any(v<1 or v>100 for v in vals) or len(set(vals))!=6:
        await message.answer("Нужно указать 6 уникальных чисел от 1 до 100: /grant 1 2 3 4 5 6"); return
    target=message.reply_to_message.from_user
    with db_connect() as conn:
        game=bingo_active(conn,message.chat.id)
        if not game or game["status"]!="registration":
            await message.answer("Выдавать числа можно только до старта Бинго."); return
        conn.execute("INSERT INTO bingo_players(game_id,user_id,username,full_name,numbers,joined_at) VALUES(?,?,?,?,?,?) "
                     "ON CONFLICT(game_id,user_id) DO UPDATE SET numbers=excluded.numbers",
                     (game["id"],target.id,target.username,target.full_name,",".join(map(str,vals)),now_iso()))
    await message.answer(f"Выданы 6 чисел игроку {escape(target.full_name)}: {vals}")

async def cmd_check(message: Message):
    if not message.from_user: return
    with db_connect() as conn:
        game=bingo_active(conn,message.chat.id)
        if not game or game["status"]!="playing":
            await message.answer("Активная игра Бинго не найдена."); return
        player=conn.execute("SELECT * FROM bingo_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
        drawn=[r["number"] for r in conn.execute("SELECT number FROM bingo_draws WHERE game_id=?",(game["id"],)).fetchall()]
    if not player:
        await message.answer("Вы не зарегистрированы в текущем Бинго."); return
    nums=list(map(int,player["numbers"].split(",")))
    matches=[n for n in nums if n in drawn]
    await message.answer(f"🎱 Ваши числа: {nums}\nСовпадения: {matches or 'пока нет'}\nПрогресс: {len(matches)}/5")

async def cmd_re(message: Message):
    if not message.from_user: return
    nums=parse_numbers(message.text.partition(" ")[2])
    if not nums:
        await message.answer("Формат: /re 10 15 25 70 99 (5 уникальных чисел 1–100)"); return
    with db_connect() as conn:
        game=bingo_active(conn,message.chat.id)
        if not game or game["status"]!="registration":
            await message.answer("Замена доступна только до начала Бинго."); return
        cur=conn.execute("UPDATE bingo_players SET numbers=? WHERE game_id=? AND user_id=?",
                         (",".join(map(str,nums)),game["id"],message.from_user.id))
    await message.answer("Комбинация заменена." if cur.rowcount else "Вы не записаны на Бинго.")

async def cmd_jokeadd(message: Message, bot: Bot):
    if not await require_admin_message(message,bot): return
    joke=message.text.partition(" ")[2].strip()
    if not joke:
        await message.answer("Использование: /jokeadd текст шутки"); return
    with db_connect() as conn: conn.execute("INSERT INTO jokes(chat_id,text) VALUES(?,?)",(message.chat.id,joke))
    await message.answer("Шутка добавлена в пул.")

async def cmd_jokes(message: Message, bot: Bot):
    if not await require_admin_message(message,bot): return
    with db_connect() as conn: rows=conn.execute("SELECT id,text FROM jokes WHERE chat_id=? ORDER BY id",(message.chat.id,)).fetchall()
    if not rows: await message.answer("Пул шуток пуст. Добавьте: /jokeadd текст"); return
    await message.answer("<b>Шутки:</b>\n"+"\n".join(f"{r['id']}. {escape(r['text'])}" for r in rows)+"\nУдаление: /jokedelete ID")

async def cmd_jokedelete(message: Message, bot: Bot):
    if not await require_admin_message(message,bot): return
    try: jid=int(message.text.partition(" ")[2].strip())
    except ValueError: await message.answer("Использование: /jokedelete ID"); return
    with db_connect() as conn: cur=conn.execute("DELETE FROM jokes WHERE chat_id=? AND id=?",(message.chat.id,jid))
    await message.answer("Удалено." if cur.rowcount else "Шутка не найдена.")

async def cmd_bingo_claim(message: Message):
    if not message.from_user or not message.text: return
    with db_connect() as conn:
        game=bingo_active(conn,message.chat.id)
        if not game or game["status"]!="playing": return
        player=conn.execute("SELECT * FROM bingo_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
        drawn={r["number"] for r in conn.execute("SELECT number FROM bingo_draws WHERE game_id=?",(game["id"],)).fetchall()}
    if not player:
        await message.reply("Вы не участник текущего Бинго."); return
    nums=list(map(int,player["numbers"].split(",")))
    if all(n in drawn for n in nums):
        with db_connect() as conn: conn.execute("UPDATE bingo_games SET status='finished' WHERE id=?",(game["id"],))
        winner_text = get_custom_text(message.chat.id, "bingo", "winner_text")
        suffix = f"\n{escape(winner_text)}" if winner_text else ""
        await message.reply(f"🏆 <b>BINGO!</b> Победитель: {escape(message.from_user.full_name)}\nКомбинация: {nums}{suffix}")
    else:
        await message.reply("Пока не подтверждается — не все ваши числа выпали.")

async def any_message_handler(message: Message, bot: Bot):
    if message.chat.type == "private":
        return
    if not message.from_user or not message.text or message.text.startswith("/") or message.text.lower().startswith("bingo"): return
    with db_connect() as conn:
        game=active_game(conn,message.chat.id)
        if game and game["status"]=="registration":
            user=message.from_user
            conn.execute("INSERT OR IGNORE INTO game_players(game_id,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
                         (game["id"],user.id,user.username,user.full_name,now_iso()))
            if conn.execute("SELECT changes()").fetchone()[0]:
                await message.reply("🙋 Вы записаны на рулетку!")
                try:
                    gm=await bot.get_chat(message.chat.id)
                    # Refresh the original game post if the stored post id is unavailable; send simple confirmation.
                except Exception: pass
    # BINGO entry only as a reply to the bot's registration post
    if message.reply_to_message and message.text:
        with db_connect() as conn:
            bg=bingo_active(conn,message.chat.id)
            if bg and bg["status"]=="registration" and message.reply_to_message.message_id==bg["registration_message_id"]:
                nums=parse_numbers(message.text)
                if nums:
                    u=message.from_user
                    conn.execute("INSERT INTO bingo_players(game_id,user_id,username,full_name,numbers,joined_at) VALUES(?,?,?,?,?,?) "
                                 "ON CONFLICT(game_id,user_id) DO UPDATE SET numbers=excluded.numbers",
                                 (bg["id"],u.id,u.username,u.full_name,",".join(map(str,nums)),now_iso()))
                    await message.reply(f"🎱 Записаны: {nums}")
                else: await message.reply("Укажите ровно 5 уникальных чисел от 1 до 100.")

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

    if action.startswith("bg"):
        with db_connect() as conn:
            bg=conn.execute("SELECT * FROM bingo_games WHERE id=?",(game_id,)).fetchone()
        if not bg:
            await callback.answer("Бинго не найдено.",show_alert=True); return
        chat_id=bg["chat_id"]
        if not await is_admin(bot,chat_id,callback.from_user.id):
            await callback.answer("Только администратор.",show_alert=True); return
        if action=="bgj":
            await callback.answer("Регистрация открыта. Ответьте на сообщение с 5 числами.",show_alert=True); return
        if action=="bgs":
            with db_connect() as conn:
                players=conn.execute("SELECT * FROM bingo_players WHERE game_id=?",(game_id,)).fetchall()
                if not players: await callback.answer("Нет участников.",show_alert=True); return
                conn.execute("UPDATE bingo_games SET status='playing' WHERE id=?",(game_id,))
            public_text = get_public_blurb(bg["chat_id"], "bingo")
            await callback.message.edit_text(
                f"🎱 Бинго #{game_id} началось!\nУчастников: {len(players)}"
                + (f"\n\n{public_text}" if public_text else ""),
                reply_markup=bingo_keyboard(game_id,"playing"),
            )
            await callback.answer("Игра началась."); return
        if action=="bgn":
            with db_connect() as conn:
                if bg["status"]!="playing": await callback.answer("Игра ещё не запущена.",show_alert=True); return
                drawn=conn.execute("SELECT number FROM bingo_draws WHERE game_id=?",(game_id,)).fetchall()
                used={r["number"] for r in drawn}
                remaining=[n for n in range(1,101) if n not in used]
                if not remaining:
                    conn.execute("UPDATE bingo_games SET status='finished' WHERE id=?",(game_id,))
                    await callback.answer("Числа закончились."); return
                number=random.choice(remaining)
                order=len(used)+1
                conn.execute("INSERT INTO bingo_draws(game_id,number,draw_order) VALUES(?,?,?)",(game_id,number,order))
                players=conn.execute("SELECT * FROM bingo_players WHERE game_id=?",(game_id,)).fetchall()
            round_text = get_custom_text(bg["chat_id"], "bingo", "round_text")
            await callback.message.answer(f"🎲 Выпало число: <b>{number}</b> ({order}/100)" + (f"\n{escape(round_text)}" if round_text else ""))
            joke = take_game_joke(bg["chat_id"], game_id, "bingo")
            if joke:
                await callback.message.answer(f"💬 {escape(joke)}")
            await callback.answer("Число выпущено."); return
        if action=="bgc":
            with db_connect() as conn: conn.execute("UPDATE bingo_games SET status='cancelled' WHERE id=?",(game_id,))
            await callback.message.edit_text(f"❌ Бинго #{game_id} отменено.")
            await callback.answer("Отменено."); return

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
            if removed:
                conn.execute("DELETE FROM game_winner_preset WHERE game_id=? AND user_id=?",
                             (game_id, callback.from_user.id))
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

        with db_connect() as conn:
            preset = conn.execute("SELECT user_id FROM game_winner_preset WHERE game_id=?",
                                  (game_id,)).fetchone()
        protected_user_id = preset["user_id"] if preset else None
        protected_player = next((p for p in alive if p["user_id"] == protected_user_id), None)
        # A preset winner is protected from elimination; if they left the game, discard the preset.
        if protected_user_id is not None and protected_player is None:
            with db_connect() as conn:
                conn.execute("DELETE FROM game_winner_preset WHERE game_id=?", (game_id,))
            protected_user_id = None
        elimination_pool = [p for p in alive if p["user_id"] != protected_user_id]
        eliminate = min(current["eliminate_count"], len(alive) - 1, len(elimination_pool))
        losers = random.sample(elimination_pool, eliminate)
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
            joke = take_game_joke(chat_id, game_id, "roulette")
            if joke:
                await callback.message.answer(f"💬 {escape(joke)}")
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
            round_text = get_custom_text(chat_id, "roulette", "round_text")
            await callback.message.answer(
                f"🎯 <b>Раунд завершён!</b>\nВыбыли: {', '.join(escape(p['full_name']) for p in losers)}"
                f"\n\nОсталось участников: {len(remaining)}"
                + (f"\n{escape(round_text)}" if round_text else "")
            )
        await refresh_game_message(bot, callback.message, game_id)
        return

    if action == "rc":
        with db_connect() as conn:
            conn.execute("UPDATE games SET status='cancelled', finished_at=? "
                         "WHERE id=? AND status IN ('registration','playing')",
                         (now_iso(), game_id))
            conn.execute("DELETE FROM game_winner_preset WHERE game_id=?", (game_id,))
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
    init_emoji_db()
    init_admin_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(admin_router)
    dp.include_router(emoji_router)

    dp.message.register(on_start, CommandStart())
    dp.message.register(cmd_help, Command("help"))
    dp.message.register(cmd_game, Command("game"))
    dp.message.register(cmd_roulette, Command("roulette"))
    dp.message.register(cmd_cancel, Command("cancelgame"))
    dp.message.register(cmd_stats, Command("stats"))
    dp.message.register(cmd_leaders, Command("leaders"))
    dp.message.register(cmd_history, Command("history"))
    dp.message.register(cmd_bingo, Command("bingo"))
    dp.message.register(cmd_check, Command("check"))
    dp.message.register(cmd_grant, Command("grant"))
    dp.message.register(cmd_re, Command("re"))
    dp.message.register(cmd_jokeadd, Command("jokeadd"))
    dp.message.register(cmd_jokes, Command("jokes"))
    dp.message.register(cmd_jokedelete, Command("jokedelete"))
    dp.message.register(cmd_bingo_claim, F.text.regexp(r"(?i)^bingo(?:\s+.*)?$"))
    dp.message.register(any_message_handler, F.text, ~F.text.startswith("/"), F.chat.type != "private")
    dp.callback_query.register(create_game_callback, F.data.startswith("newgame:"))
    dp.callback_query.register(callback_router, F.data.startswith(("rj:", "ru:", "rs:", "re:", "rm:", "rb:", "rr:", "rc:", "bgj:", "bgs:", "bgn:", "bgc:")))
    
    await bot.set_my_commands([
        BotCommand(command="game", description="Создать игру TURAN (администратор)"),
        BotCommand(command="check", description="Проверить числа Бинго"),
        BotCommand(command="grant", description="Выдать 6 чисел игроку (администратор)"),
        BotCommand(command="re", description="Заменить числа Бинго"),

        BotCommand(command="stats", description="Моя статистика"),
        BotCommand(command="leaders", description="Таблица лидеров"),
        BotCommand(command="history", description="Последние игры"),
        BotCommand(command="cancelgame", description="Отменить игру (администратор)"),
        BotCommand(command="panel", description="Личная панель TURAN"),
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
