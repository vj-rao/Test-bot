"""Game Center emoji and Telegram Dice tournaments for aiogram 3."""
import os
import random
import sqlite3
import asyncio
from datetime import datetime, timezone

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from game_admin import get_public_blurb, get_custom_text, take_game_joke

DB_PATH = os.getenv("DB_PATH", "roulette.sqlite3")
router = Router(name="game_center_emoji_games")
GAMES = {
    "darts": ("🎯", "Дартс", 6),
    "football": ("⚽", "Футбол", 5),
    "basketball": ("🏀", "Баскетбол", 5),
    "dice": ("🎲", "Кубик", 6),
    "bowling": ("🎳", "Боулинг", 6),
    "coin": ("🪙", "Монетка", 2),
    "race": ("🏁", "Гонки", 100),
    "slots": ("🎰", "Слот-машина", 64),
}
ROLL_OPTIONS = (1, 2, 3, 5, 10)
WAIT_OPTIONS = (1, 2, 3)

# One active manual throw per game/chat. The Event is signalled by the dice-message handler.
pending_turns = {}
round_locks = {}


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_emoji_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS emoji_games (
          id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
          game_type TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'individual',
          rolls INTEGER NOT NULL DEFAULT 3, status TEXT NOT NULL DEFAULT 'registration',
          round_no INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
          wait_minutes INTEGER NOT NULL DEFAULT 2
        );
        CREATE TABLE IF NOT EXISTS emoji_players (
          game_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
          full_name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
          total_score INTEGER NOT NULL DEFAULT 0, joined_at TEXT NOT NULL,
          PRIMARY KEY(game_id,user_id), FOREIGN KEY(game_id) REFERENCES emoji_games(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS emoji_results (
          game_id INTEGER NOT NULL, round_no INTEGER NOT NULL, user_id INTEGER NOT NULL,
          score INTEGER NOT NULL, rolls_json TEXT NOT NULL,
          PRIMARY KEY(game_id,round_no,user_id)
        );
        CREATE TABLE IF NOT EXISTS emoji_pairs (
          game_id INTEGER NOT NULL, round_no INTEGER NOT NULL, pair_no INTEGER NOT NULL,
          user1 INTEGER NOT NULL, user2 INTEGER, PRIMARY KEY(game_id,round_no,pair_no)
        );
        CREATE TABLE IF NOT EXISTS emoji_elimination_queue (
          game_id INTEGER NOT NULL, round_no INTEGER NOT NULL, user_id INTEGER NOT NULL,
          PRIMARY KEY(game_id,round_no,user_id)
        );
        """)
        # Safe migration for databases created by older versions.
        columns = {row["name"] for row in c.execute("PRAGMA table_info(emoji_games)")}
        if "wait_minutes" not in columns:
            c.execute("ALTER TABLE emoji_games ADD COLUMN wait_minutes INTEGER NOT NULL DEFAULT 2")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def admin(bot, chat_id, user_id):
    try:
        m = await bot.get_chat_member(chat_id, user_id)
        return m.status in ("creator", "administrator")
    except Exception:
        return False


def active_game(c, chat_id):
    return c.execute(
        "SELECT * FROM emoji_games WHERE chat_id=? AND status IN ('registration','playing','review') ORDER BY id DESC LIMIT 1",
        (chat_id,)
    ).fetchone()


def player_rows(c, gid, active_only=False):
    q = "SELECT * FROM emoji_players WHERE game_id=?"
    if active_only:
        q += " AND active=1"
    return c.execute(q + " ORDER BY joined_at,user_id", (gid,)).fetchall()


def name(p):
    return esc(p['full_name']) + (f" (@{esc(p['username'])})" if p['username'] else "")


def generate_auto_outcomes(kind, rolls):
    """Generate one round of automatic outcomes for coin and racing games."""
    if not isinstance(rolls, int) or rolls < 1:
        raise ValueError("rolls must be a positive integer")
    if kind == "coin":
        return [random.randint(0, 1) for _ in range(rolls)]
    if kind == "race":
        return [random.randint(1, 6) for _ in range(rolls)]
    raise ValueError(f"Unsupported automatic game: {kind}")


def kb(g):
    gid, status = g['id'], g['status']
    if status == 'registration':
        rows = [
            [InlineKeyboardButton(text="🙋 Участвовать", callback_data=f"eg:join:{gid}")],
            [InlineKeyboardButton(text="⚙️ Формат турнира", callback_data=f"eg:mode:{gid}"),
             InlineKeyboardButton(text="🎲 Броски", callback_data=f"eg:rolls:{gid}")],
            [InlineKeyboardButton(text=f"⏱ Время броска: {g['wait_minutes']} мин.", callback_data=f"eg:wait:{gid}")],
            [InlineKeyboardButton(text="▶️ Начать турнир", callback_data=f"eg:start:{gid}")],
            [InlineKeyboardButton(text="❌ Отменить", callback_data=f"eg:cancel:{gid}")]
        ]
    elif status == 'playing':
        rows = [
            [InlineKeyboardButton(text="🎲 Провести броски тура", callback_data=f"eg:play:{gid}")],
            [InlineKeyboardButton(text="❌ Завершить турнир", callback_data=f"eg:finish:{gid}")]
        ]
    elif status == 'review':
        rows = [
            [InlineKeyboardButton(text="👥 Выбрать выбывающих", callback_data=f"eg:elim:{gid}")],
            [InlineKeyboardButton(text="✅ Подтвердить выбывание", callback_data=f"eg:confirm:{gid}")],
            [InlineKeyboardButton(text="➡️ Следующий тур", callback_data=f"eg:next:{gid}")],
            [InlineKeyboardButton(text="🏁 Завершить турнир", callback_data=f"eg:finish:{gid}")]
        ]
    else:
        rows = []
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def status_text(c, g):
    icon, title, _ = GAMES[g['game_type']]
    players = player_rows(c, g['id'], g['status'] != 'registration')
    allp = player_rows(c, g['id'])
    text = f"{icon} <b>Game Center — {title}</b> | Турнир #{g['id']}\n"
    text += f"Формат: {'парный' if g['mode']=='pairs' else 'личный'} | Бросков за тур: {g['rolls']}\n"
    text += f"Время на бросок: {g['wait_minutes']} мин. | Тур: {g['round_no']} | Участников: {len(players) if g['status']!='registration' else len(allp)}\n\n"
    for p in players:
        text += f"• {name(p)} — {p['total_score']} очк.\n"
    if g['status'] == 'registration':
        text += "\nНажмите «Участвовать», чтобы записаться."
    elif g['status'] == 'review':
        text += "\n<b>Результаты тура готовы.</b> Администратор вручную выбирает выбывающих."
    public_text = get_public_blurb(g['chat_id'], g['game_type'])
    if public_text:
        text += "\n\n" + public_text
    return text


@router.message(Command("emoji"))
async def create_emoji_game(message: Message, bot):
    if message.chat.type == 'private':
        await message.answer("Создайте турнир в группе командой /emoji.")
        return
    if not message.from_user or not await admin(bot, message.chat.id, message.from_user.id):
        await message.answer("Создавать турнир может только администратор группы.")
        return
    with db() as c:
        old = active_game(c, message.chat.id)
        if old:
            await message.answer(f"В этой группе уже есть активный турнир #{old['id']}.")
            return
        rows = [[InlineKeyboardButton(text=f"{v[0]} {v[1]}", callback_data=f"eg:new:{k}")] for k, v in GAMES.items()]
    await message.answer("🎮 <b>Game Center — выберите игру</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(F.dice)
async def receive_manual_dice(message: Message):
    """Accept only the expected user's Telegram-native dice with the expected emoji."""
    if not message.from_user or not message.dice:
        return
    pending = pending_turns.get(message.chat.id)
    if not pending:
        return
    if message.from_user.id != pending["user_id"]:
        return
    if message.dice.emoji != pending["emoji"]:
        try:
            await message.reply(f"Сейчас нужен бросок {pending['emoji']}. Отправьте правильный эмодзи.")
        except Exception:
            pass
        return
    if not pending["event"].is_set():
        pending["value"] = message.dice.value
        pending["event"].set()


@router.callback_query(F.data.startswith("eg:"))
async def emoji_callback(cb: CallbackQuery, bot):
    if not cb.data or not cb.message or not cb.from_user:
        await cb.answer()
        return
    parts = cb.data.split(":")
    action = parts[1]

    if action == 'new':
        kind = parts[2]
        if kind not in GAMES:
            await cb.answer("Неизвестная игра", show_alert=True)
            return
        if not await admin(bot, cb.message.chat.id, cb.from_user.id):
            await cb.answer("Только администратор", show_alert=True)
            return
        with db() as c:
            if active_game(c, cb.message.chat.id):
                await cb.answer("В группе уже есть активный турнир", show_alert=True)
                return
            cur = c.execute(
                "INSERT INTO emoji_games(chat_id,game_type,created_at) VALUES(?,?,?)",
                (cb.message.chat.id, kind, now())
            )
            gid = cur.lastrowid
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            text = status_text(c, g)
        await cb.message.edit_text(text, reply_markup=kb(g))
        await cb.answer("Турнир создан")
        return

    try:
        gid = int(parts[2])
    except (ValueError, IndexError):
        await cb.answer("Некорректный запрос", show_alert=True)
        return

    with db() as c:
        g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
        if not g:
            await cb.answer("Турнир не найден", show_alert=True)
            return
        if action == 'join':
            if g['status'] != 'registration':
                await cb.answer("Регистрация закрыта", show_alert=True)
                return
            u = cb.from_user
            c.execute(
                "INSERT OR IGNORE INTO emoji_players(game_id,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
                (gid, u.id, u.username, u.full_name, now())
            )
            joined = c.execute("SELECT changes()").fetchone()[0]
            await cb.answer("Вы записаны" if joined else "Вы уже участвуете")
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            await cb.message.edit_text(status_text(c, g), reply_markup=kb(g))
            return
        chat_id = g['chat_id']

    if not await admin(bot, chat_id, cb.from_user.id):
        await cb.answer("Это действие доступно только администратору", show_alert=True)
        return

    if action == 'mode':
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="👤 Личный чемпионат", callback_data=f"eg:setmode:{gid}:individual")],
            [InlineKeyboardButton(text="👥 Парный турнир", callback_data=f"eg:setmode:{gid}:pairs")]
        ])
        await cb.message.answer("Выберите формат:", reply_markup=markup)
        await cb.answer()
        return

    if action == 'setmode':
        mode = parts[3]
        if mode not in ('individual', 'pairs'):
            await cb.answer("Неверный формат", show_alert=True)
            return
        with db() as c:
            c.execute("UPDATE emoji_games SET mode=? WHERE id=? AND status='registration'", (mode, gid))
        await cb.answer("Формат сохранён")
        await refresh(cb, gid)
        return

    if action == 'rolls':
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{n} бросок(а)", callback_data=f"eg:setrolls:{gid}:{n}")]
            for n in ROLL_OPTIONS
        ])
        await cb.message.answer("Сколько бросков делает каждый участник за тур?", reply_markup=markup)
        await cb.answer()
        return

    if action == 'setrolls':
        try:
            n = int(parts[3])
        except (ValueError, IndexError):
            n = 0
        if n not in ROLL_OPTIONS:
            await cb.answer("Недопустимое число бросков", show_alert=True)
            return
        with db() as c:
            c.execute("UPDATE emoji_games SET rolls=? WHERE id=? AND status='registration'", (n, gid))
        await cb.answer(f"Установлено: {n}")
        await refresh(cb, gid)
        return

    if action == 'wait':
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{n} минута" if n == 1 else f"{n} минуты",
                                  callback_data=f"eg:setwait:{gid}:{n}")]
            for n in WAIT_OPTIONS
        ])
        await cb.message.answer("Сколько времени дать участнику на каждый ручной бросок?", reply_markup=markup)
        await cb.answer()
        return

    if action == 'setwait':
        try:
            n = int(parts[3])
        except (ValueError, IndexError):
            n = 0
        if n not in WAIT_OPTIONS:
            await cb.answer("Выберите 1, 2 или 3 минуты", show_alert=True)
            return
        with db() as c:
            c.execute("UPDATE emoji_games SET wait_minutes=? WHERE id=? AND status='registration'", (n, gid))
        await cb.answer(f"Время ожидания: {n} мин.")
        await refresh(cb, gid)
        return

    if action == 'start':
        with db() as c:
            players = player_rows(c, gid, True)
            if len(players) < 2:
                await cb.answer("Нужно минимум 2 участника", show_alert=True)
                return
            c.execute("UPDATE emoji_games SET status='playing',round_no=1 WHERE id=?", (gid,))
            if g['mode'] == 'pairs':
                create_pairs(c, gid, 1, players)
        await cb.answer("Турнир начался")
        await refresh(cb, gid)
        return

    if action == 'play':
        await cb.answer("Начинаю ручные броски…")
        await play_round(cb.message, bot, gid)
        return

    if action == 'elim':
        with db() as c:
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            if g['status'] != 'review':
                await cb.answer("Сначала проведите тур", show_alert=True)
                return
            ps = player_rows(c, gid, True)
            queued = {r['user_id'] for r in c.execute(
                "SELECT user_id FROM emoji_elimination_queue WHERE game_id=? AND round_no=?",
                (gid, g['round_no'])
            )}
        buttons = []
        for p in ps:
            prefix = "☑️" if p['user_id'] in queued else "⬜"
            buttons.append([InlineKeyboardButton(
                text=f"{prefix} {p['full_name'][:35]}",
                callback_data=f"eg:toggle:{gid}:{p['user_id']}"
            )])
        await cb.message.answer("Отметьте участников, которых исключить:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        await cb.answer()
        return

    if action == 'toggle':
        try:
            uid = int(parts[3])
        except (ValueError, IndexError):
            await cb.answer("Некорректный участник", show_alert=True)
            return
        with db() as c:
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            if g['status'] != 'review':
                await cb.answer("Нет активного выбора", show_alert=True)
                return
            exists = c.execute(
                "SELECT 1 FROM emoji_elimination_queue WHERE game_id=? AND round_no=? AND user_id=?",
                (gid, g['round_no'], uid)
            ).fetchone()
            if exists:
                c.execute("DELETE FROM emoji_elimination_queue WHERE game_id=? AND round_no=? AND user_id=?",
                          (gid, g['round_no'], uid))
            else:
                c.execute("INSERT OR IGNORE INTO emoji_elimination_queue VALUES(?,?,?)", (gid, g['round_no'], uid))
            ps = player_rows(c, gid, True)
            queued = {r['user_id'] for r in c.execute(
                "SELECT user_id FROM emoji_elimination_queue WHERE game_id=? AND round_no=?",
                (gid, g['round_no'])
            )}
        buttons = [[InlineKeyboardButton(
            text=f"{'☑️' if p['user_id'] in queued else '⬜'} {p['full_name'][:35]}",
            callback_data=f"eg:toggle:{gid}:{p['user_id']}"
        )] for p in ps]
        await cb.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        await cb.answer("Список обновлён")
        return

    if action == 'confirm':
        with db() as c:
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            queued = c.execute(
                "SELECT user_id FROM emoji_elimination_queue WHERE game_id=? AND round_no=?",
                (gid, g['round_no'])
            ).fetchall()
            if not queued:
                await cb.answer("Сначала отметьте хотя бы одного участника", show_alert=True)
                return
            for row in queued:
                c.execute("UPDATE emoji_players SET active=0 WHERE game_id=? AND user_id=?", (gid, row['user_id']))
            left = player_rows(c, gid, True)
            if len(left) <= 1:
                c.execute("UPDATE emoji_games SET status='finished' WHERE id=?", (gid,))
        await cb.answer(f"Исключено: {len(queued)}")
        await refresh(cb, gid)
        if len(left) == 1:
            winner_text = get_custom_text(chat_id, g['game_type'], "winner_text")
            suffix = f"\n{esc(winner_text)}" if winner_text else ""
            await cb.message.answer(f"🏆 Победитель турнира: <b>{name(left[0])}</b>{suffix}")
        elif not left:
            await cb.message.answer("Турнир завершён без победителя: все участники исключены.")
        return

    if action == 'next':
        with db() as c:
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            if g['status'] != 'review':
                await cb.answer("Сначала завершите текущий тур", show_alert=True)
                return
            ps = player_rows(c, gid, True)
            if len(ps) <= 1:
                await cb.answer("Недостаточно участников", show_alert=True)
                return
            nr = g['round_no'] + 1
            c.execute("UPDATE emoji_games SET round_no=?,status='playing' WHERE id=?", (nr, gid))
            c.execute("DELETE FROM emoji_elimination_queue WHERE game_id=?", (gid,))
            if g['mode'] == 'pairs':
                create_pairs(c, gid, nr, ps)
        await cb.answer("Следующий тур начат")
        await refresh(cb, gid)
        return

    if action == 'finish':
        cancel_pending_for_chat(chat_id)
        with db() as c:
            c.execute("UPDATE emoji_games SET status='finished' WHERE id=?", (gid,))
        await cb.answer("Турнир завершён")
        await refresh(cb, gid)
        return

    if action == 'cancel':
        cancel_pending_for_chat(chat_id)
        with db() as c:
            c.execute("UPDATE emoji_games SET status='cancelled' WHERE id=?", (gid,))
        await cb.answer("Турнир отменён")
        await refresh(cb, gid)
        return

    await cb.answer("Неизвестное действие", show_alert=True)


def cancel_pending_for_chat(chat_id):
    pending = pending_turns.get(chat_id)
    if pending:
        pending["cancelled"] = True
        pending["event"].set()


async def refresh(cb, gid):
    with db() as c:
        g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
        if not g:
            return
        txt = status_text(c, g)
        markup = kb(g)
    try:
        await cb.message.edit_text(txt, reply_markup=markup)
    except Exception:
        await cb.message.answer(txt, reply_markup=markup)


def create_pairs(c, gid, round_no, players):
    c.execute("DELETE FROM emoji_pairs WHERE game_id=? AND round_no=?", (gid, round_no))
    arr = list(players)
    random.shuffle(arr)
    for i in range(0, len(arr), 2):
        p2 = arr[i + 1]['user_id'] if i + 1 < len(arr) else None
        c.execute("INSERT INTO emoji_pairs VALUES(?,?,?,?,?)",
                  (gid, round_no, i // 2 + 1, arr[i]['user_id'], p2))


async def play_round(message, bot, gid):
    # Prevent double-clicks from launching two overlapping rounds.
    lock = round_locks.setdefault(gid, asyncio.Lock())
    if lock.locked():
        await message.answer("⏳ Этот тур уже проводится. Дождитесь его завершения.")
        return

    async with lock:
        with db() as c:
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            if not g or g['status'] != 'playing':
                return
            ps = player_rows(c, gid, True)
            round_no, rolls, kind, mode = g['round_no'], g['rolls'], g['game_type'], g['mode']
            wait_seconds = int(g['wait_minutes']) * 60
            pairs = c.execute(
                "SELECT * FROM emoji_pairs WHERE game_id=? AND round_no=? ORDER BY pair_no",
                (gid, round_no)
            ).fetchall()

        icon, title, _ = GAMES[kind]
        round_text = get_custom_text(g['chat_id'], kind, "round_text")
        if kind == "coin":
            attempt_description = f"Подбрасываний монеты за тур: {rolls}."
        elif kind == "race":
            attempt_description = f"Этапов гонки за тур: {rolls}."
        else:
            attempt_description = (
                f"Каждому участнику: {rolls} ручных броск(а).\n"
                f"На каждый бросок даётся {wait_seconds // 60} мин."
            )
        await message.answer(
            f"{icon} <b>{title}: тур {round_no}</b>\n"
            + attempt_description
            + (f"\n{esc(round_text)}" if round_text else "")
        )
        totals = {}

        if kind in ("coin", "race"):
            for p in ps:
                outcomes = generate_auto_outcomes(kind, rolls)
                total = sum(outcomes)
                if kind == "coin":
                    sequence = " · ".join("Орёл" if value else "Решка" for value in outcomes)
                    detail = f"{sequence}\nОрлов: {total} из {rolls}"
                else:
                    sequence = " + ".join(map(str, outcomes))
                    detail = f"Продвижение: {sequence} = <b>{total} шагов</b>"
                totals[p["user_id"]] = total
                with db() as c:
                    c.execute(
                        "INSERT OR REPLACE INTO emoji_results VALUES(?,?,?,?,?)",
                        (gid, round_no, p["user_id"], total, ",".join(map(str, outcomes)))
                    )
                    c.execute(
                        "UPDATE emoji_players SET total_score=total_score+? WHERE game_id=? AND user_id=?",
                        (total, gid, p["user_id"])
                    )
                await message.answer(f"{icon} {name(p)} — {detail}")
            if mode == "pairs":
                lines = ["<b>Парные результаты:</b>"]
                for pair in pairs:
                    a = next((x for x in ps if x["user_id"] == pair["user1"]), None)
                    b = next((x for x in ps if x["user_id"] == pair["user2"]), None) if pair["user2"] else None
                    if a and b:
                        sa, sb = totals.get(a["user_id"], 0), totals.get(b["user_id"], 0)
                        lines.append(
                            f"Пара {pair['pair_no']}: {name(a)} — {sa} + {sb} — {name(b)}"
                            f" | сумма пары: <b>{sa + sb}</b>"
                        )
                    elif a:
                        lines.append(
                            f"Пара {pair['pair_no']}: {name(a)} получает автоматический проход (нечётное число игроков)."
                        )
                await message.answer("\n".join(lines))
            with db() as c:
                c.execute("UPDATE emoji_games SET status='review' WHERE id=? AND status='playing'", (gid,))
                g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
                txt = status_text(c, g)
            await message.answer(txt, reply_markup=kb(g))
            joke = take_game_joke(g["chat_id"], gid, kind)
            if joke:
                await message.answer(f"💬 {esc(joke)}")
            return

        for p in ps:
            # A timed-out participant loses this round only (zero score) and stays active.
            scores = []
            timed_out = False
            for roll_index in range(1, rolls + 1):
                with db() as c:
                    current = c.execute("SELECT status FROM emoji_games WHERE id=?", (gid,)).fetchone()
                if not current or current["status"] != "playing":
                    cancel_pending_for_chat(message.chat.id)
                    return

                event = asyncio.Event()
                pending = {
                    "game_id": gid,
                    "user_id": p["user_id"],
                    "emoji": icon,
                    "event": event,
                    "value": None,
                    "cancelled": False,
                }
                pending_turns[message.chat.id] = pending
                await message.answer(
                    f"🎯 Сейчас бросает <b>{name(p)}</b>.\n"
                    f"Бросок {roll_index} из {rolls}: отправьте в этот чат эмодзи {icon}.\n"
                    f"⏳ Время ожидания: {wait_seconds // 60} мин."
                )
                try:
                    await asyncio.wait_for(event.wait(), timeout=wait_seconds)
                except asyncio.TimeoutError:
                    timed_out = True
                finally:
                    if pending_turns.get(message.chat.id) is pending:
                        pending_turns.pop(message.chat.id, None)

                if pending["cancelled"]:
                    return
                if timed_out:
                    await message.answer(
                        f"⌛ {name(p)} не успел сделать бросок. "
                        "Техническое поражение в этом туре; участник остаётся в турнире."
                    )
                    scores = []
                    break

                value = pending["value"]
                if value is None:
                    timed_out = True
                    scores = []
                    break
                scores.append(value)
                await message.answer(f"✅ Бросок {roll_index}/{rolls}: <b>{value}</b>")

            if timed_out:
                total = 0
                stored_rolls = "timeout"
            else:
                total = sum(scores)
                stored_rolls = ",".join(map(str, scores))

            totals[p['user_id']] = total
            with db() as c:
                c.execute(
                    "INSERT OR REPLACE INTO emoji_results VALUES(?,?,?,?,?)",
                    (gid, round_no, p['user_id'], total, stored_rolls)
                )
                if not timed_out:
                    c.execute(
                        "UPDATE emoji_players SET total_score=total_score+? WHERE game_id=? AND user_id=?",
                        (total, gid, p['user_id'])
                    )
            if not timed_out:
                await message.answer(f"{name(p)}: {' + '.join(map(str, scores))} = <b>{total}</b>")

        if mode == 'pairs':
            lines = ["<b>Парные результаты:</b>"]
            for pair in pairs:
                a = next((x for x in ps if x['user_id'] == pair['user1']), None)
                b = next((x for x in ps if x['user_id'] == pair['user2']), None) if pair['user2'] else None
                if a and b:
                    lines.append(f"Пара {pair['pair_no']}: {name(a)} — {totals.get(a['user_id'], 0)} : "
                                 f"{totals.get(b['user_id'], 0)} — {name(b)}")
                elif a:
                    lines.append(f"Пара {pair['pair_no']}: {name(a)} получает автоматический проход (нечётное число игроков).")
            await message.answer('\n'.join(lines))

        with db() as c:
            # Do not overwrite a status changed by an administrator during the round.
            c.execute("UPDATE emoji_games SET status='review' WHERE id=? AND status='playing'", (gid,))
            g = c.execute("SELECT * FROM emoji_games WHERE id=?", (gid,)).fetchone()
            if not g or g['status'] != 'review':
                return
            txt = status_text(c, g)
        await message.answer(txt, reply_markup=kb(g))
        joke = take_game_joke(g['chat_id'], gid, kind)
        if joke:
            await message.answer(f"💬 {esc(joke)}")
