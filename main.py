import asyncio
import json
import logging
import os
import random
import re
import sqlite3
from datetime import datetime, timezone
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "roulette.sqlite3")
ELIMINATION_OPTIONS = (1, 2, 3, 5, 10)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("roulette")


def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with db_connect() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS games (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            game_type TEXT NOT NULL DEFAULT 'roulette', status TEXT NOT NULL DEFAULT 'registration',
            eliminate_count INTEGER NOT NULL DEFAULT 1, jokes_json TEXT NOT NULL DEFAULT '[]',
            used_jokes_json TEXT NOT NULL DEFAULT '[]', drawn_lines_json TEXT NOT NULL DEFAULT '[]',
            drawn_numbers_json TEXT NOT NULL DEFAULT '[]', board_msg_id INTEGER,
            created_at TEXT NOT NULL, finished_at TEXT
        );
        CREATE TABLE IF NOT EXISTS game_players (
            game_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT, full_name TEXT NOT NULL,
            joined_at TEXT NOT NULL, alive INTEGER NOT NULL DEFAULT 1, place INTEGER,
            numbers_json TEXT NOT NULL DEFAULT '[]', required_count INTEGER NOT NULL DEFAULT 5,
            PRIMARY KEY (game_id,user_id), FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS chat_content (chat_id INTEGER PRIMARY KEY, rules TEXT NOT NULL DEFAULT '', sponsors TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS admin_pending (chat_id INTEGER NOT NULL, admin_id INTEGER NOT NULL, field TEXT NOT NULL, target_user_id INTEGER, PRIMARY KEY (chat_id,admin_id));
        CREATE TABLE IF NOT EXISTS game_winner_preset (game_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, FOREIGN KEY (game_id) REFERENCES games(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS player_stats (chat_id INTEGER NOT NULL,user_id INTEGER NOT NULL,username TEXT,full_name TEXT NOT NULL,games_played INTEGER NOT NULL DEFAULT 0,wins INTEGER NOT NULL DEFAULT 0,eliminations INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(chat_id,user_id));
        """)
        game_cols = {r[1] for r in conn.execute("PRAGMA table_info(games)")}
        for col, definition in [("game_type","TEXT NOT NULL DEFAULT 'roulette'"),("jokes_json","TEXT NOT NULL DEFAULT '[]'"),("used_jokes_json","TEXT NOT NULL DEFAULT '[]'"),("drawn_lines_json","TEXT NOT NULL DEFAULT '[]'"),("drawn_numbers_json","TEXT NOT NULL DEFAULT '[]'"),("board_msg_id","INTEGER")]:
            if col not in game_cols:
                conn.execute(f"ALTER TABLE games ADD COLUMN {col} {definition}")
        player_cols = {r[1] for r in conn.execute("PRAGMA table_info(game_players)")}
        for col, definition in [("numbers_json","TEXT NOT NULL DEFAULT '[]'"),("required_count","INTEGER NOT NULL DEFAULT 5")]:
            if col not in player_cols:
                conn.execute(f"ALTER TABLE game_players ADD COLUMN {col} {definition}")
        pending_cols = {r[1] for r in conn.execute("PRAGMA table_info(admin_pending)")}
        if "target_user_id" not in pending_cols:
            conn.execute("ALTER TABLE admin_pending ADD COLUMN target_user_id INTEGER")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def loads_list(raw):
    try:
        data = json.loads(raw or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def dumps_list(data):
    return json.dumps(data, ensure_ascii=False)


def active_game(conn, chat_id, game_type=None):
    sql = "SELECT * FROM games WHERE chat_id=? AND status IN ('registration','playing')"
    args = [chat_id]
    if game_type:
        sql += " AND game_type=?"
        args.append(game_type)
    return conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()


def get_players(conn, game_id, alive_only=False):
    sql = "SELECT * FROM game_players WHERE game_id=?"
    if alive_only:
        sql += " AND alive=1"
    return conn.execute(sql + " ORDER BY joined_at,user_id", (game_id,)).fetchall()


def display_name(player):
    name = escape(player["full_name"])
    return f"{name} (@{escape(player['username'])})" if player["username"] else name


def parse_bingo_numbers(text, expected_count):
    tokens = re.findall(r"-?\d+", text)
    if len(tokens) != expected_count:
        return False, f"Нужно указать ровно {expected_count} чисел от 1 до 99."
    nums = []
    for token in tokens:
        val = int(token)
        if not 1 <= val <= 99:
            return False, f"Число {val} вне диапазона от 1 до 99."
        if val in nums:
            return False, f"Числа не должны повторяться (повтор: {val})."
        nums.append(val)
    return True, nums


def mode_selector_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎲 Рулетка", callback_data="mode:roulette"), InlineKeyboardButton(text="🎱 Бинго", callback_data="mode:bingo")]])


def roulette_keyboard(game_id, status):
    if status == "registration":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🙋 Зарегистрироваться", callback_data=f"rj:{game_id}"), InlineKeyboardButton(text="🚫 Отказаться", callback_data=f"ru:{game_id}")],
            [InlineKeyboardButton(text="🔀 Перемешать", callback_data=f"rm:{game_id}"), InlineKeyboardButton(text="▶️ Начать игру", callback_data=f"rb:{game_id}")],
            [InlineKeyboardButton(text="⚙️ Администрирование", callback_data=f"rs:{game_id}")],
            [InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")]])
    if status == "playing":
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎯 Провести раунд", callback_data=f"rr:{game_id}")],
            [InlineKeyboardButton(text="🔀 Перемешать выживших", callback_data=f"rm:{game_id}")],
            [InlineKeyboardButton(text="⚙️ Администрирование", callback_data=f"rs:{game_id}")],
            [InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")]])
    return None


def bingo_keyboard(game_id, status):
    if status == "registration":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="▶️ Начать бинго", callback_data=f"bb:{game_id}")],[InlineKeyboardButton(text="⚙️ Администрирование", callback_data=f"bs:{game_id}")],[InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")]])
    if status == "playing":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎱 Вытянуть линию (5 чисел)", callback_data=f"bd:{game_id}")],[InlineKeyboardButton(text="⚙️ Администрирование", callback_data=f"bs:{game_id}")],[InlineKeyboardButton(text="❌ Отменить игру", callback_data=f"rc:{game_id}")]])
    return None


def game_keyboard(game):
    return bingo_keyboard(game["id"], game["status"]) if game["game_type"] == "bingo" else roulette_keyboard(game["id"], game["status"])


def get_chat_content(conn, chat_id):
    return conn.execute("SELECT rules,sponsors FROM chat_content WHERE chat_id=?", (chat_id,)).fetchone()


def roulette_text(conn, game):
    alive = get_players(conn, game["id"], alive_only=(game["status"] == "playing"))
    all_players = get_players(conn, game["id"])
    jokes = loads_list(game["jokes_json"])
    if game["status"] == "registration":
        text = f"🎲 <b>Рулетка на выбывание — игра #{game['id']}</b>\nУчастников: <b>{len(all_players)}</b>\nЗа раунд выбывает: <b>{game['eliminate_count']}</b>\nШуток в списке: <b>{len(jokes)}</b>\n\nНажмите «Зарегистрироваться» или ответьте на это сообщение любым сообщением.\n"
        content = get_chat_content(conn, game["chat_id"])
        if content and content["rules"]:
            text += "\n📜 <b>Правила:</b>\n" + escape(content["rules"]) + "\n"
        if content and content["sponsors"]:
            text += "\n🤝 <b>Спонсоры:</b>\n" + escape(content["sponsors"]) + "\n"
    else:
        text = f"🎲 <b>Игра #{game['id']} — идёт игра</b>\nОсталось игроков: <b>{len(alive)}</b>\nЗа раунд выбывает: <b>{game['eliminate_count']}</b>\n\n"
    return text + ("\n".join("• " + display_name(p) for p in alive) if alive else "\nПока никого нет.")


def bingo_text(conn, game):
    players = get_players(conn, game["id"])
    lines = loads_list(game["drawn_lines_json"])
    drawn = set(loads_list(game["drawn_numbers_json"]))
    if game["status"] == "registration":
        text = f"🎱 <b>Бинго — игра #{game['id']}</b>\nУчастников: <b>{len(players)}</b>\nЗапись: ответьте на это сообщение, указав 5 чисел от 1 до 99 (например: <code>21 7 55 77 88</code>).\nСменить числа до старта: <code>/re 10 20 30 40 50</code>.\n"
        content = get_chat_content(conn, game["chat_id"])
        if content and content["rules"]:
            text += "\n📜 <b>Правила:</b>\n" + escape(content["rules"]) + "\n"
        if content and content["sponsors"]:
            text += "\n🤝 <b>Спонсоры:</b>\n" + escape(content["sponsors"]) + "\n"
        if players:
            text += "\n<b>Участники:</b>\n" + "\n".join(f"• {display_name(p)} — {', '.join(map(str,loads_list(p['numbers_json'])))}" for p in players)
        else:
            text += "\nПока никого нет."
        return text
    text = f"🎱 <b>Бинго #{game['id']} — идёт игра</b>\nВыпало уникальных чисел: <b>{len(drawn)} из 99</b> | Раундов: <b>{len(lines)}</b>\nПроверка: <code>/check</code> | Для заявления о победе напишите <code>bingo</code>.\n"
    for p in players:
        nums = loads_list(p["numbers_json"])
        shown = " ".join(f"<b>[{n}]</b>" if n in drawn else str(n) for n in nums)
        text += f"\n• {display_name(p)} — {shown}"
    return text


def game_text(conn, game):
    return bingo_text(conn, game) if game["game_type"] == "bingo" else roulette_text(conn, game)


def format_drawn_board(game_id, lines):
    header = f"📋 <b>Выпавшие линии — Бинго #{game_id}</b>\n"
    return header + ("Пока линий нет." if not lines else "\n".join(f"Раунд {i}: " + " · ".join(f"<b>{n}</b>" for n in line) for i,line in enumerate(lines,1)))


async def update_pinned_bingo_board(bot, conn, game, lines):
    chat_id, game_id, old_msg_id = game["chat_id"], game["id"], game["board_msg_id"]
    if old_msg_id:
        try: await bot.unpin_chat_message(chat_id=chat_id, message_id=old_msg_id)
        except Exception: pass
        try: await bot.delete_message(chat_id=chat_id, message_id=old_msg_id)
        except Exception: pass
    board = await bot.send_message(chat_id=chat_id, text=format_drawn_board(game_id, lines))
    try: await bot.pin_chat_message(chat_id=chat_id, message_id=board.message_id, disable_notification=True)
    except Exception as exc: log.warning("Не удалось закрепить сообщение линий бинго: %s", exc)
    conn.execute("UPDATE games SET board_msg_id=? WHERE id=?", (board.message_id, game_id))


def pick_next_joke(conn, game):
    jokes = [j.strip() for j in loads_list(game["jokes_json"]) if isinstance(j,str) and j.strip()]
    if not jokes: return None, False
    used = set(loads_list(game["used_jokes_json"]))
    available = [j for j in jokes if j not in used]
    reset = False
    if not available: used.clear(); available = list(jokes); reset = True
    chosen = random.choice(available); used.add(chosen)
    conn.execute("UPDATE games SET used_jokes_json=? WHERE id=?", (dumps_list(list(used)), game["id"]))
    return chosen, reset


async def is_admin(bot, chat_id, user_id):
    try: return (await bot.get_chat_member(chat_id, user_id)).status in ("creator","administrator")
    except Exception: return False


async def require_admin_message(message, bot):
    if not message.from_user or not await is_admin(bot,message.chat.id,message.from_user.id):
        await message.answer("Эту команду может выполнять только администратор группы.")
        return False
    return True


async def refresh_game_message(bot, message, game_id):
    with db_connect() as conn:
        game = conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        if not game: return
        text, markup = game_text(conn,game), game_keyboard(game)
    try: await message.edit_text(text,reply_markup=markup)
    except Exception as exc: log.info("Could not edit game message: %s",exc)


async def start_roulette_game(bot,message,game_id):
    with db_connect() as conn:
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
        if not game or game["status"]!="registration": await message.answer("Эта игра уже не находится на этапе регистрации."); return
        players=get_players(conn,game_id)
        if len(players)<2: await message.answer("Для начала игры нужно минимум 2 участника."); return
        conn.execute("UPDATE games SET status='playing' WHERE id=?",(game_id,))
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
        text=game_text(conn,game)
    await message.answer("🚦 <b>Игра началась!</b>\n\n"+text,reply_markup=roulette_keyboard(game_id,"playing"))


async def start_bingo_game(bot,message,game_id):
    with db_connect() as conn:
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
        if not game or game["status"]!="registration": await message.answer("Эта игра уже не находится на этапе регистрации."); return
        players=get_players(conn,game_id)
        if not players: await message.answer("Для старта бинго нужен хотя бы 1 участник."); return
        for p in players:
            nums=loads_list(p["numbers_json"]); req=p["required_count"] or 5
            if len(nums)!=req: await message.answer(f"У участника {display_name(p)} указано {len(nums)} чисел вместо {req}."); return
        conn.execute("UPDATE games SET status='playing' WHERE id=?",(game_id,))
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone(); text=game_text(conn,game)
    await message.answer("🚦 <b>Бинго началось!</b>\n\n"+text,reply_markup=bingo_keyboard(game_id,"playing"))


async def finish_game(bot,chat_id,game_id,winner):
    with db_connect() as conn:
        players=get_players(conn,game_id)
        for p in players:
            conn.execute("""INSERT INTO player_stats(chat_id,user_id,username,full_name,games_played,wins,eliminations)
            VALUES(?,?,?,?,1,?,?) ON CONFLICT(chat_id,user_id) DO UPDATE SET username=excluded.username,full_name=excluded.full_name,
            games_played=player_stats.games_played+1,wins=player_stats.wins+excluded.wins,eliminations=player_stats.eliminations+excluded.eliminations""",
            (chat_id,p["user_id"],p["username"],p["full_name"],1 if p["user_id"]==winner["user_id"] else 0,0 if p["alive"] else 1))
        conn.execute("UPDATE games SET status='finished',finished_at=? WHERE id=?",(now_iso(),game_id))
    await bot.send_message(chat_id,f"🏆 <b>Игра #{game_id} завершена!</b>\nПобедитель: {display_name(winner)}")


async def on_start(message):
    await message.answer("Привет! Выберите режим игры:\nКоманды: /menu, /roulette, /bingo, /check, /re, /stats, /leaders, /history, /cancelroulette, /help",reply_markup=mode_selector_keyboard())


async def cmd_menu(message):
    await message.answer("Выберите игру:",reply_markup=mode_selector_keyboard())


async def cmd_help(message):
    await message.answer("<b>Команды бота</b>\n/menu — выбор режима (Рулетка / Бинго)\n/roulette — создать игру «Рулетка» (администратор)\n/bingo — создать игру «Бинго» (администратор)\n/check — проверить свои числа в активном Бинго\n/re 1 2 3 4 5 — сменить числа в Бинго до старта\n/stats — ваша статистика в этой группе\n/leaders — таблица лидеров\n/history — последние завершённые игры\n/cancelroulette — отменить текущую игру (администратор)\n/help — помощь")


async def create_game_in_chat(message,bot,game_type):
    if message.chat.type=="private": await message.answer("Добавьте меня в группу и используйте команду там."); return
    if not await require_admin_message(message,bot): return
    with db_connect() as conn:
        existing=active_game(conn,message.chat.id)
        if existing: await message.answer("В этой группе уже есть активная игра."); return
        game_id=conn.execute("INSERT INTO games(chat_id,game_type,status,eliminate_count,created_at) VALUES(?,?,?,?,?)",(message.chat.id,game_type,"registration",1,now_iso())).lastrowid
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone(); text=game_text(conn,game)
    await message.answer(text,reply_markup=game_keyboard(game))


async def cmd_roulette(message,bot): await create_game_in_chat(message,bot,"roulette")
async def cmd_bingo(message,bot): await create_game_in_chat(message,bot,"bingo")


async def cmd_cancel(message,bot):
    if message.chat.type=="private": await message.answer("Эта команда работает в группе."); return
    if not await require_admin_message(message,bot): return
    with db_connect() as conn:
        game=active_game(conn,message.chat.id)
        if not game: await message.answer("Активной игры нет."); return
        conn.execute("UPDATE games SET status='cancelled',finished_at=? WHERE id=?",(now_iso(),game["id"]))
    await message.answer(f"Игра #{game['id']} отменена.")


async def cmd_check(message):
    if not message.from_user or message.chat.type=="private": return
    with db_connect() as conn:
        game=active_game(conn,message.chat.id,"bingo")
        if not game: await message.answer("Сейчас нет активной игры Бинго."); return
        player=conn.execute("SELECT * FROM game_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
        if not player: await message.reply("Вы не участвуете в текущем Бинго."); return
        nums=loads_list(player["numbers_json"]); drawn=set(loads_list(game["drawn_numbers_json"])); req=player["required_count"] or len(nums) or 5
        parts=[f"<b>[{n}]</b>" if n in drawn else str(n) for n in nums]; matched=sum(n in drawn for n in nums)
    await message.reply(f"🔍 <b>Ваши числа в Бинго #{game['id']}</b> (нужно {req}):\n"+" ".join(parts)+f"\nСовпадений: <b>{matched}/{req}</b>")


async def cmd_re(message):
    if not message.from_user or message.chat.type=="private" or not message.text: return
    with db_connect() as conn:
        game=active_game(conn,message.chat.id,"bingo")
        if not game: await message.reply("Сейчас нет активной игры Бинго."); return
        if game["status"]!="registration": await message.reply("Сменить числа можно только до старта игры."); return
        player=conn.execute("SELECT * FROM game_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
        if not player: await message.reply("Вы ещё не зарегистрированы в этом Бинго. Ответьте на сообщение бота с числами."); return
        req=player["required_count"] or 5
        raw=message.text.split(maxsplit=1)[1] if len(message.text.split(maxsplit=1))>1 else ""
        ok,res=parse_bingo_numbers(raw,req)
        if not ok: await message.reply(f"❌ {res} Пример: <code>/re {' '.join(str(i*10) for i in range(1,req+1))}</code>"); return
        conn.execute("UPDATE game_players SET numbers_json=? WHERE game_id=? AND user_id=?",(dumps_list(res),game["id"],message.from_user.id))
    await message.reply(f"✅ Числа обновлены: <b>{' '.join(map(str,res))}</b>")


async def cmd_stats(message):
    if not message.from_user: return
    with db_connect() as conn: row=conn.execute("SELECT * FROM player_stats WHERE chat_id=? AND user_id=?",(message.chat.id,message.from_user.id)).fetchone()
    if not row: await message.answer("У вас пока нет статистики в этой группе."); return
    await message.answer(f"📊 <b>Ваша статистика</b>\nИгр: {row['games_played']}\nПобед: {row['wins']}\nВыбываний: {row['eliminations']}")


async def cmd_leaders(message):
    with db_connect() as conn: rows=conn.execute("SELECT * FROM player_stats WHERE chat_id=? ORDER BY wins DESC,games_played DESC,eliminations ASC LIMIT 10",(message.chat.id,)).fetchall()
    if not rows: await message.answer("Таблица лидеров пока пуста."); return
    lines=["🏆 <b>Таблица лидеров</b>"]
    for i,p in enumerate(rows,1): lines.append(f"{i}. {display_name(p)} — побед: <b>{p['wins']}</b>, игр: {p['games_played']}")
    await message.answer("\n".join(lines))


async def cmd_history(message):
    with db_connect() as conn: rows=conn.execute("SELECT id,game_type,created_at,finished_at FROM games WHERE chat_id=? AND status='finished' ORDER BY id DESC LIMIT 10",(message.chat.id,)).fetchall()
    if not rows: await message.answer("Завершённых игр пока нет."); return
    lines=["📚 <b>Последние завершённые игры</b>"]
    for g in rows: lines.append(f"Игра #{g['id']} ({'Бинго' if g['game_type']=='bingo' else 'Рулетка'}) — {g['finished_at'] or g['created_at']}")
    await message.answer("\n".join(lines))


async def register_roulette_user(conn,game_id,user):
    conn.execute("INSERT OR IGNORE INTO game_players(game_id,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",(game_id,user.id,user.username,user.full_name,now_iso()))
    return conn.execute("SELECT changes()").fetchone()[0]==1


async def handle_bingo_claim(message,bot,game):
    if not message.from_user or not message.text: return
    m=re.match(r"^bingo(?:\s+(.+))?$",message.text.strip(),flags=re.IGNORECASE)
    if not m: return
    with db_connect() as conn:
        player=conn.execute("SELECT * FROM game_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
        if not player: return
        card=set(loads_list(player["numbers_json"])); drawn=set(loads_list(game["drawn_numbers_json"])); req=player["required_count"] or len(card) or 5
        extra=(m.group(1) or "").strip()
        if extra:
            claimed=[int(x) for x in re.findall(r"\d+",extra)]
            if len(set(claimed))!=req or set(claimed)!=card: await message.reply("❌ Указанные числа не совпадают с вашей карточкой или не собраны."); return
        if len(card)<req or not card.issubset(drawn): await message.reply("❌ Пока выпали не все ваши числа! Проверьте через /check."); return
        winner=player
    await finish_game(bot,message.chat.id,game["id"],winner)


async def group_text_handler(message,bot):
    if not message.from_user: return
    if message.text and not message.text.startswith("/"):
        if message.chat.type=="private":
            with db_connect() as conn:
                pending=conn.execute("SELECT chat_id,field,target_user_id FROM admin_pending WHERE admin_id=? ORDER BY rowid DESC LIMIT 1",(message.from_user.id,)).fetchone()
                if pending:
                    chat_id,field,target_uid=pending["chat_id"],pending["field"],pending["target_user_id"]
                    if field in ("rules","sponsors"):
                        conn.execute("INSERT OR IGNORE INTO chat_content(chat_id) VALUES(?)",(chat_id,))
                        conn.execute(f"UPDATE chat_content SET {field}=? WHERE chat_id=?",(message.text.strip(),chat_id))
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(chat_id,message.from_user.id)); await message.answer("Сохранено. Текст обновлён."); return
                    if field=="jokes":
                        game=active_game(conn,chat_id,"roulette")
                        if not game: conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(chat_id,message.from_user.id)); await message.answer("Активной игры рулетки не найдено."); return
                        jokes=[x.strip() for x in message.text.splitlines() if x.strip()]
                        conn.execute("UPDATE games SET jokes_json=?,used_jokes_json='[]' WHERE id=?",(dumps_list(jokes),game["id"]))
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(chat_id,message.from_user.id)); await message.answer(f"Сохранено шуток: <b>{len(jokes)}</b>. Список для текущей игры обновлён."); return
                    if field=="bingo_set_6" and target_uid:
                        game=active_game(conn,chat_id,"bingo")
                        if not game: await message.answer("Активного Бинго не найдено."); return
                        ok,res=parse_bingo_numbers(message.text,6)
                        if not ok: await message.answer(f"❌ {res} Введите ровно 6 чисел от 1 до 99."); return
                        conn.execute("UPDATE game_players SET required_count=6,numbers_json=? WHERE game_id=? AND user_id=?",(dumps_list(res),game["id"],target_uid))
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(chat_id,message.from_user.id)); await message.answer(f"✅ Игроку выдано 6 чисел: <b>{' '.join(map(str,res))}</b>."); return
        else:
            with db_connect() as conn: pending=conn.execute("SELECT field,target_user_id FROM admin_pending WHERE chat_id=? AND admin_id=?",(message.chat.id,message.from_user.id)).fetchone()
            if pending and await is_admin(bot,message.chat.id,message.from_user.id):
                field,target_uid=pending["field"],pending["target_user_id"]
                with db_connect() as conn:
                    if field in ("rules","sponsors"):
                        conn.execute("INSERT OR IGNORE INTO chat_content(chat_id) VALUES(?)",(message.chat.id,)); conn.execute(f"UPDATE chat_content SET {field}=? WHERE chat_id=?",(message.text.strip(),message.chat.id))
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(message.chat.id,message.from_user.id)); await message.reply("Сохранено. Новое содержание будет отображаться в игровом сообщении."); return
                    if field=="jokes":
                        game=active_game(conn,message.chat.id,"roulette")
                        if game:
                            jokes=[x.strip() for x in message.text.splitlines() if x.strip()]
                            conn.execute("UPDATE games SET jokes_json=?,used_jokes_json='[]' WHERE id=?",(dumps_list(jokes),game["id"])); await message.reply(f"Сохранено шуток: <b>{len(jokes)}</b>.")
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(message.chat.id,message.from_user.id)); return
                    if field=="bingo_set_6" and target_uid:
                        game=active_game(conn,message.chat.id,"bingo")
                        if game:
                            ok,res=parse_bingo_numbers(message.text,6)
                            if not ok: await message.reply(f"❌ {res} Введите ровно 6 чисел от 1 до 99."); return
                            conn.execute("UPDATE game_players SET required_count=6,numbers_json=? WHERE game_id=? AND user_id=?",(dumps_list(res),game["id"],target_uid)); await message.reply(f"✅ Игроку выдано 6 чисел: <b>{' '.join(map(str,res))}</b>.")
                        conn.execute("DELETE FROM admin_pending WHERE chat_id=? AND admin_id=?",(message.chat.id,message.from_user.id)); return
    if message.chat.type=="private": return
    if message.text and re.match(r"^bingo(?:\s+.+)?$",message.text.strip(),flags=re.IGNORECASE):
        with db_connect() as conn: b_game=active_game(conn,message.chat.id,"bingo")
        if b_game and b_game["status"]=="playing": await handle_bingo_claim(message,bot,b_game); return
    if not message.reply_to_message: return
    replied=message.reply_to_message
    if not replied.from_user or replied.from_user.id!=bot.id: return
    content=(message.text or message.caption or "").strip()
    if not content or content.startswith("/"): return
    with db_connect() as conn:
        game=active_game(conn,message.chat.id)
        if not game: return
        if game["game_type"]=="roulette":
            if game["status"]!="registration": await message.reply("Сейчас нет открытой регистрации."); return
            added=await register_roulette_user(conn,game["id"],message.from_user); await message.reply("🙋 Вы зарегистрированы!" if added else "Вы уже участвуете."); return
        if game["game_type"]=="bingo":
            if game["status"]!="registration": await message.reply("Регистрация на Бинго уже закрыта."); return
            existing=conn.execute("SELECT * FROM game_players WHERE game_id=? AND user_id=?",(game["id"],message.from_user.id)).fetchone()
            expected=existing["required_count"] if existing and existing["required_count"] else 5
            ok,res=parse_bingo_numbers(content,expected)
            if not ok: await message.reply(f"❌ {res} Пример: <code>21 7 55 77 88</code>"); return
            conn.execute("""INSERT INTO game_players(game_id,user_id,username,full_name,joined_at,numbers_json,required_count)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(game_id,user_id) DO UPDATE SET username=excluded.username,full_name=excluded.full_name,numbers_json=excluded.numbers_json""",
            (game["id"],message.from_user.id,message.from_user.username,message.from_user.full_name,now_iso(),dumps_list(res),expected))
            await message.reply(f"🎟 Вы записаны в Бинго! Ваши числа: <b>{' '.join(map(str,res))}</b>")


async def callback_router(callback,bot):
    if not callback.data or not callback.message or not callback.from_user: await callback.answer(); return
    if callback.data.startswith("mode:"):
        chosen=callback.data.split(":",1)[1]
        if chosen not in ("roulette","bingo"): await callback.answer("Неизвестный режим.",show_alert=True); return
        if callback.message.chat.type=="private": await callback.answer("Выберите режим в групповом чате.",show_alert=True); return
        if not await is_admin(bot,callback.message.chat.id,callback.from_user.id): await callback.answer("Только администратор может запустить игру.",show_alert=True); return
        await callback.answer(); await create_game_in_chat(callback.message,bot,chosen); return
    try: action,game_id_s,*rest=callback.data.split(":"); game_id=int(game_id_s)
    except (ValueError,TypeError,IndexError): await callback.answer("Некорректное действие.",show_alert=True); return
    with db_connect() as conn:
        game=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
        if not game: await callback.answer("Игра не найдена.",show_alert=True); return
        chat_id=game["chat_id"]
        if action=="rj":
            if game["status"]!="registration": await callback.answer("Регистрация уже закрыта.",show_alert=True); return
            added=await register_roulette_user(conn,game_id,callback.from_user); await callback.answer("Вы зарегистрированы!" if added else "Вы уже участвуете."); await refresh_game_message(bot,callback.message,game_id); return
        if action=="ru":
            if game["status"]!="registration": await callback.answer("Отказ возможен только до начала игры.",show_alert=True); return
            conn.execute("DELETE FROM game_players WHERE game_id=? AND user_id=?",(game_id,callback.from_user.id)); removed=conn.execute("SELECT changes()").fetchone()[0]==1
            await callback.answer("Регистрация отменена." if removed else "Вы не зарегистрированы."); await refresh_game_message(bot,callback.message,game_id); return
    if not await is_admin(bot,chat_id,callback.from_user.id): await callback.answer("Только администратор может это сделать.",show_alert=True); return
    if action=="rs":
        buttons=[[InlineKeyboardButton(text=f"🎯 Выбывает: {n}",callback_data=f"re:{game_id}:{n}")] for n in ELIMINATION_OPTIONS]
        buttons += [[InlineKeyboardButton(text="🃏 Настроить шутки",callback_data=f"rjokes:{game_id}")],[InlineKeyboardButton(text="👥 Удалить участника",callback_data=f"ra:{game_id}")],[InlineKeyboardButton(text="🏆 Предустановить победителя",callback_data=f"rw:{game_id}")],[InlineKeyboardButton(text="♻️ Снять предустановку",callback_data=f"rwc:{game_id}")],[InlineKeyboardButton(text="📜 Изменить правила",callback_data=f"rt:{game_id}:rules")],[InlineKeyboardButton(text="🤝 Изменить спонсоров",callback_data=f"rt:{game_id}:sponsors")]]
        try: await bot.send_message(callback.from_user.id,f"⚙️ <b>Администрирование рулетки #{game_id}</b>",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)); await callback.answer("Настройки отправлены вам в личные сообщения.")
        except Exception: await callback.answer("Напишите боту /start в личные сообщения, затем повторите.",show_alert=True)
        return
    if action=="bs":
        buttons=[[InlineKeyboardButton(text="🔢 Выдать игроку 6 чисел",callback_data=f"b6pick:{game_id}")],[InlineKeyboardButton(text="📜 Изменить правила",callback_data=f"rt:{game_id}:rules")],[InlineKeyboardButton(text="🤝 Изменить спонсоров",callback_data=f"rt:{game_id}:sponsors")]]
        try: await bot.send_message(callback.from_user.id,f"⚙️ <b>Администрирование Бинго #{game_id}</b>",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)); await callback.answer("Настройки отправлены вам в личные сообщения.")
        except Exception: await callback.answer("Напишите боту /start в личные сообщения, затем повторите.",show_alert=True)
        return
    if action=="b6pick":
        with db_connect() as conn: players=get_players(conn,game_id)
        if not players: await callback.message.answer("В Бинго пока нет зарегистрированных игроков."); await callback.answer(); return
        buttons=[[InlineKeyboardButton(text=f"🔢 {p['full_name']}",callback_data=f"b6set:{game_id}:{p['user_id']}")] for p in players]
        await callback.message.answer("Выберите игрока, которому нужно выдать 6 чисел (от 1 до 99):",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)); await callback.answer(); return
    if action=="b6set":
        try: uid=int(rest[0])
        except Exception: await callback.answer("Некорректный выбор.",show_alert=True); return
        with db_connect() as conn: conn.execute("INSERT OR REPLACE INTO admin_pending(chat_id,admin_id,field,target_user_id) VALUES(?,?,?,?)",(chat_id,callback.from_user.id,"bingo_set_6",uid))
        await callback.message.answer("Отправьте одним сообщением 6 чисел от 1 до 99 через пробел (например: <code>5 18 34 59 77 92</code>)."); await callback.answer(); return
    if action=="rjokes":
        with db_connect() as conn: conn.execute("INSERT OR REPLACE INTO admin_pending(chat_id,admin_id,field,target_user_id) VALUES(?,?,?,NULL)",(chat_id,callback.from_user.id,"jokes"))
        await callback.message.answer("Отправьте список шуток для этой игры — <b>каждая шутка с новой строки</b>.\nКоличество шуток может быть любым. В игре они будут выбираться случайно и не повторяться."); await callback.answer(); return
    if action=="rw":
        if game["status"] not in ("registration","playing"): await callback.answer("Эта игра уже завершена.",show_alert=True); return
        with db_connect() as conn: candidates=get_players(conn,game_id,alive_only=(game["status"]=="playing"))
        if not candidates: await callback.answer("Нет участников для выбора победителя.",show_alert=True); return
        buttons=[[InlineKeyboardButton(text=f"🏆 {p['full_name']}",callback_data=f"rwv:{game_id}:{p['user_id']}")] for p in candidates]
        await callback.message.answer("Выберите участника, которого заранее назначить победителем.",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)); await callback.answer(); return
    if action=="rwv":
        try: uid=int(rest[0])
        except Exception: await callback.answer("Некорректный выбор.",show_alert=True); return
        with db_connect() as conn:
            current=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
            candidate=conn.execute("SELECT * FROM game_players WHERE game_id=? AND user_id=? AND alive=1",(game_id,uid)).fetchone()
            if candidate and current and current["status"] in ("registration","playing"): conn.execute("INSERT OR REPLACE INTO game_winner_preset(game_id,user_id) VALUES(?,?)",(game_id,uid))
        if not candidate or not current or current["status"] not in ("registration","playing"): await callback.answer("Этот участник недоступен для выбора.",show_alert=True); return
        await callback.answer("Предустановка сохранена."); await callback.message.answer("🏆 Предустановка победителя сохранена."); return
    if action=="rwc":
        with db_connect() as conn: conn.execute("DELETE FROM game_winner_preset WHERE game_id=?",(game_id,))
        await callback.answer("Предустановка победителя снята."); await callback.message.answer("♻️ Предустановка победителя снята."); return
    if action=="ra":
        if game["status"]!="registration": await callback.answer("Удалять участников можно только до начала игры.",show_alert=True); return
        with db_connect() as conn: players=get_players(conn,game_id)
        if not players: await callback.message.answer("Список участников пуст.")
        else:
            buttons=[[InlineKeyboardButton(text=f"❌ {p['full_name']}",callback_data=f"rd:{game_id}:{p['user_id']}")] for p in players]
            await callback.message.answer("Выберите участника для удаления:",reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        await callback.answer(); return
    if action=="rd":
        try: uid=int(rest[0])
        except Exception: await callback.answer("Некорректное действие",show_alert=True); return
        with db_connect() as conn:
            conn.execute("DELETE FROM game_players WHERE game_id=? AND user_id=? AND EXISTS(SELECT 1 FROM games WHERE id=? AND status='registration')",(game_id,uid,game_id)); removed=conn.execute("SELECT changes()").fetchone()[0]==1
        await callback.answer("Участник удалён." if removed else "Не удалось удалить участника."); await refresh_game_message(bot,callback.message,game_id); return
    if action=="rt":
        field=rest[0] if rest else ""
        if field not in ("rules","sponsors"): await callback.answer("Неизвестное поле",show_alert=True); return
        with db_connect() as conn: conn.execute("INSERT OR REPLACE INTO admin_pending(chat_id,admin_id,field,target_user_id) VALUES(?,?,?,NULL)",(chat_id,callback.from_user.id,field))
        await callback.message.answer(("Отправьте одним сообщением текст правил игры." if field=="rules" else "Отправьте одним сообщением описание спонсоров.")+"\n(Следующее ваше сообщение будет сохранено.)"); await callback.answer(); return
    if action=="re":
        try: amount=int(rest[0])
        except ValueError: await callback.answer("Неверное значение.",show_alert=True); return
        if amount not in ELIMINATION_OPTIONS: await callback.answer("Недопустимое количество.",show_alert=True); return
        with db_connect() as conn: conn.execute("UPDATE games SET eliminate_count=? WHERE id=? AND status='registration'",(amount,game_id))
        await callback.answer(f"За раунд будет выбывать: {amount}"); await refresh_game_message(bot,callback.message,game_id); return
    if action=="rm":
        with db_connect() as conn:
            players=get_players(conn,game_id,alive_only=(game["status"]=="playing")); random.shuffle(players)
            for i,p in enumerate(players): conn.execute("UPDATE game_players SET joined_at=? WHERE game_id=? AND user_id=?",(f"{now_iso()}-{i:04d}",game_id,p["user_id"]))
        await callback.answer("Порядок перемешан!"); await refresh_game_message(bot,callback.message,game_id); return
    if action=="rb":
        if game["status"]!="registration": await callback.answer("Игра уже запущена или завершена.",show_alert=True); return
        await callback.answer("Запускаю игру!"); await start_roulette_game(bot,callback.message,game_id); await refresh_game_message(bot,callback.message,game_id); return
    if action=="bb":
        if game["status"]!="registration": await callback.answer("Бинго уже запущено или завершено.",show_alert=True); return
        await callback.answer("Запускаю Бинго!"); await start_bingo_game(bot,callback.message,game_id); await refresh_game_message(bot,callback.message,game_id); return
    if action=="bd":
        if game["status"]!="playing": await callback.answer("Бинго сейчас не идёт.",show_alert=True); return
        with db_connect() as conn:
            current=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
            drawn=set(loads_list(current["drawn_numbers_json"]))
            # Сначала выдаём ещё не выпадавшие числа. После исчерпания пула
            # начинаем новый цикл по диапазону 1..99, не останавливая игру.
            pool=[n for n in range(1,100) if n not in drawn]
            if len(pool)<5:
                pool=list(range(1,100))
            line=sorted(random.sample(pool,5))
            lines=loads_list(current["drawn_lines_json"]); lines.append(line); drawn.update(line)
            conn.execute("UPDATE games SET drawn_lines_json=?,drawn_numbers_json=? WHERE id=?",(dumps_list(lines),dumps_list(sorted(drawn)),game_id))
            updated=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone(); await update_pinned_bingo_board(bot,conn,updated,lines)
        await callback.answer("Линия вытянута!"); await callback.message.answer(f"🎱 <b>Раунд #{len(lines)} — новая линия:</b>\n"+" · ".join(f"<b>{n}</b>" for n in line)); await refresh_game_message(bot,callback.message,game_id); return
    if action=="rr":
        if game["status"]!="playing": await callback.answer("Игра сейчас не идёт.",show_alert=True); return
        with db_connect() as conn:
            current=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone(); alive=get_players(conn,game_id,alive_only=True); losers=[]; joke_entries=[]; remaining=alive
            if len(alive)<=1: winner=alive[0] if alive else None
            else:
                preset=conn.execute("SELECT user_id FROM game_winner_preset WHERE game_id=?",(game_id,)).fetchone(); protected=preset["user_id"] if preset else None
                pool=[p for p in alive if p["user_id"]!=protected] if protected else alive
                eliminate=min(current["eliminate_count"],len(pool))
                if not protected: eliminate=min(eliminate,len(alive)-1)
                losers=random.sample(pool,eliminate) if eliminate else []
                for p in losers:
                    conn.execute("UPDATE game_players SET alive=0 WHERE game_id=? AND user_id=?",(game_id,p["user_id"]))
                    joke,reset=pick_next_joke(conn,current); current=conn.execute("SELECT * FROM games WHERE id=?",(game_id,)).fetchone()
                    if joke: joke_entries.append((dict(p),joke,reset))
                remaining=get_players(conn,game_id,alive_only=True); random.shuffle(remaining)
                for i,p in enumerate(remaining): conn.execute("UPDATE game_players SET joined_at=? WHERE game_id=? AND user_id=?",(f"{now_iso()}-{i:04d}",game_id,p["user_id"]))
                winner=remaining[0] if len(remaining)==1 else None
        await callback.answer("Раунд проведён!")
        if winner: await finish_game(bot,chat_id,game_id,winner); await refresh_game_message(bot,callback.message,game_id)
        else:
            round_msg=await callback.message.answer(f"🎯 <b>Раунд завершён!</b>\nВыбыли:\n"+"\n".join(f"❌ {display_name(p)}" for p in losers)+f"\n\nОсталось участников: {len(remaining)}")
            for p,joke,reset in joke_entries: await bot.send_message(chat_id,f"{'♻️ Шутки закончились, начинаю заново.\n' if reset else ''}🃏 {display_name(p)} — {escape(joke)}",reply_to_message_id=round_msg.message_id)
            await refresh_game_message(bot,callback.message,game_id)
        return
    if action=="rc":
        with db_connect() as conn: conn.execute("UPDATE games SET status='cancelled',finished_at=? WHERE id=? AND status IN ('registration','playing')",(now_iso(),game_id))
        await callback.answer("Игра отменена.")
        try: await callback.message.edit_text(f"❌ Игра #{game_id} отменена администратором.")
        except Exception: await callback.message.answer(f"❌ Игра #{game_id} отменена администратором.")
        return
    await callback.answer("Неизвестное действие.",show_alert=True)


async def main():
    if not BOT_TOKEN: raise RuntimeError("Не задан BOT_TOKEN. Укажите токен через переменную окружения.")
    init_db(); bot=Bot(BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML)); dp=Dispatcher()
    dp.message.register(on_start,CommandStart()); dp.message.register(cmd_menu,Command("menu")); dp.message.register(cmd_help,Command("help"))
    dp.message.register(cmd_roulette,Command("roulette")); dp.message.register(cmd_bingo,Command("bingo")); dp.message.register(cmd_check,Command("check"))
    dp.message.register(cmd_re,Command("re")); dp.message.register(cmd_cancel,Command("cancelroulette")); dp.message.register(cmd_stats,Command("stats"))
    dp.message.register(cmd_leaders,Command("leaders")); dp.message.register(cmd_history,Command("history")); dp.message.register(group_text_handler,F.text)
    dp.callback_query.register(callback_router,F.data.startswith(("mode:","rj:","ru:","rs:","re:","rm:","rb:","rr:","rc:","ra:","rd:","rt:","rw:","rwv:","rwc:","rjokes:","bb:","bd:","bs:","b6pick:","b6set:")))
    await bot.set_my_commands([BotCommand(command="menu",description="Выбор режима (Рулетка / Бинго)"),BotCommand(command="roulette",description="Создать игру «Рулетка» (администратор)"),BotCommand(command="bingo",description="Создать игру «Бинго» (администратор)"),BotCommand(command="check",description="Проверить числа в Бинго"),BotCommand(command="re",description="Сменить числа в Бинго до старта"),BotCommand(command="stats",description="Моя статистика"),BotCommand(command="leaders",description="Таблица лидеров"),BotCommand(command="history",description="Последние игры"),BotCommand(command="cancelroulette",description="Отменить игру (администратор)"),BotCommand(command="help",description="Помощь")])
    log.info("Бот запускается. Polling активен.")
    try: await dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types())
    finally: await bot.session.close()


if __name__=="__main__":
    asyncio.run(main())
