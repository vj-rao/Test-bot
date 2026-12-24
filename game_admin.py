"""Private Game Center admin panel and per-game text settings for aiogram 3."""
import os
import sqlite3
from html import escape

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

DB_PATH = os.getenv("DB_PATH", "roulette.sqlite3")
router = Router(name="game_center_admin")

GAME_LABELS = {
    "roulette": "🔫 Русская рулетка",
    "bingo": "🎱 Бинго",
    "darts": "🎯 Дартс",
    "football": "⚽ Футбол",
    "basketball": "🏀 Баскетбол",
    "dice": "🎲 Кубик",
    "bowling": "🎳 Боулинг",
    "coin": "🪙 Монетка",
    "race": "🏁 Гонки",
    "slots": "🎰 Слот-машина",
}
SETTING_LABELS = {
    "rules": "📜 Правила игры",
    "sponsor": "🤝 Спонсор",
    "jokes": "😂 Шутки и игровые реплики",
    "welcome": "👋 Приветствие игры",
    "round_text": "🎲 Текст раунда",
    "winner_text": "🏆 Поздравление победителя",
    "eliminate_count": "☠️ Количество выбывающих за раунд (рулетка)",
}


def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_admin_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS turan_admin_sessions (
            user_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, game_type TEXT,
            state TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS turan_game_settings (
            chat_id INTEGER NOT NULL, game_type TEXT NOT NULL,
            rules TEXT NOT NULL DEFAULT '', sponsor TEXT NOT NULL DEFAULT '',
            welcome TEXT NOT NULL DEFAULT '', round_text TEXT NOT NULL DEFAULT '',
            winner_text TEXT NOT NULL DEFAULT '',
            eliminate_count INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY(chat_id, game_type)
        );
        CREATE TABLE IF NOT EXISTS turan_game_jokes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            game_type TEXT NOT NULL, joke_text TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS turan_game_joke_usage (
            game_id INTEGER NOT NULL, joke_id INTEGER NOT NULL,
            PRIMARY KEY(game_id, joke_id)
        );
        CREATE TABLE IF NOT EXISTS game_winner_preset (
            game_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL
        );
        """)
        columns = {row["name"] for row in c.execute("PRAGMA table_info(turan_game_settings)")}
        if "eliminate_count" not in columns:
            c.execute("ALTER TABLE turan_game_settings ADD COLUMN eliminate_count INTEGER NOT NULL DEFAULT 1")


def get_session(user_id):
    with db() as c:
        return c.execute("SELECT * FROM turan_admin_sessions WHERE user_id=?", (user_id,)).fetchone()


def set_session(user_id, chat_id, game_type=None, state=None):
    with db() as c:
        c.execute("""INSERT INTO turan_admin_sessions(user_id,chat_id,game_type,state,updated_at)
        VALUES(?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET
        chat_id=excluded.chat_id, game_type=excluded.game_type, state=excluded.state,
        updated_at=CURRENT_TIMESTAMP""", (user_id, chat_id, game_type, state))


def get_settings(chat_id, game_type):
    with db() as c:
        row = c.execute("SELECT * FROM turan_game_settings WHERE chat_id=? AND game_type=?",
                        (chat_id, game_type)).fetchone()
        jokes = c.execute("SELECT id,joke_text FROM turan_game_jokes WHERE chat_id=? AND game_type=? ORDER BY id",
                          (chat_id, game_type)).fetchall()
    return row, jokes


def home_kb(chat_id):
    rows = [[InlineKeyboardButton(text=label, callback_data=f"ta:game:{key}")]
            for key, label in GAME_LABELS.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_kb(game_type):
    rows = [[InlineKeyboardButton(text=label, callback_data=f"ta:edit:{game_type}:{key}")]
            for key, label in SETTING_LABELS.items()
            if key != "eliminate_count" or game_type == "roulette"]
    if game_type == "roulette":
        rows.append([InlineKeyboardButton(text="🏆 Предустановить победителя", callback_data="ta:winner_list")])
        rows.append([InlineKeyboardButton(text="♻️ Снять предустановку", callback_data="ta:winner_clear")])
    rows.append([InlineKeyboardButton(text="⬅️ К выбору игры", callback_data="ta:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_settings(chat_id, game_type):
    row, jokes = get_settings(chat_id, game_type)
    rules = row["rules"] if row else ""
    sponsor = row["sponsor"] if row else ""
    welcome = row["welcome"] if row else ""
    round_text = row["round_text"] if row else ""
    winner_text = row["winner_text"] if row else ""
    preset_label = "—"
    if game_type == "roulette":
        with db() as c:
            active = c.execute(
                "SELECT id FROM games WHERE chat_id=? AND status='registration' ORDER BY id DESC LIMIT 1",
                (chat_id,)
            ).fetchone()
            preset = c.execute(
                "SELECT gp.full_name FROM game_winner_preset p "
                "JOIN game_players gp ON gp.game_id=p.game_id AND gp.user_id=p.user_id "
                "WHERE p.game_id=?",
                (active["id"],)
            ).fetchone() if active else None
        preset_label = preset["full_name"] if preset else "не задана"
    label = GAME_LABELS[game_type]
    return (f"⚙️ <b>Настройки: {label}</b>\n\n"
            f"📜 Правила: {'заданы' if rules else 'не заданы'}\n"
            f"🤝 Спонсор: {'задан' if sponsor else 'не задан'}\n"
            f"😂 Игровых реплик: {len(jokes)}\n"
            f"👋 Приветствие: {'задано' if welcome else 'по умолчанию'}\n"
            f"🎲 Текст раунда: {'задан' if round_text else 'по умолчанию'}\n"
            f"🏆 Поздравление: {'задано' if winner_text else 'по умолчанию'}\n"
            f"🏆 Предустановка победителя: {escape(preset_label) if game_type == 'roulette' else '—'}\n"
            f"☠️ Выбывающих за раунд: {row['eliminate_count'] if row and game_type == 'roulette' else '—'}\n\n"
            "Выбери параметр для редактирования.")


async def verify_admin(bot, chat_id, user_id):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


@router.message(Command("panel", "admin"))
async def panel_command(message: Message, bot):
    if message.chat.type == "private":
        session = get_session(message.from_user.id) if message.from_user else None
        if session and await verify_admin(bot, session["chat_id"], message.from_user.id):
            set_session(message.from_user.id, session["chat_id"])
            await message.answer("🏛 <b>GAME CONTROL</b>\nВыберите игру:", reply_markup=home_kb(session["chat_id"]))
        else:
            await message.answer("Откройте панель из группы командой /panel, чтобы подтвердить права администратора.")
        return
    if not message.from_user or not await verify_admin(bot, message.chat.id, message.from_user.id):
        await message.answer("Панель доступна только администраторам группы.")
        return
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=game_{message.chat.id}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔐 Открыть Game Control", url=link)]])
    await message.answer("Управление играми и настройками доступно в личном чате с ботом.", reply_markup=kb)


async def handle_start_payload(message: Message, bot, payload: str):
    if not (payload.startswith("game_") or payload.startswith("turan_")) or message.chat.type != "private" or not message.from_user:
        return False
    try:
        chat_id = int(payload.split("_", 1)[1])
    except ValueError:
        await message.answer("Некорректная ссылка панели. Вернитесь в группу и используйте /panel.")
        return True
    if not await verify_admin(bot, chat_id, message.from_user.id):
        await message.answer("⛔ У вас нет прав администратора в этой группе.")
        return True
    set_session(message.from_user.id, chat_id)
    chat = await bot.get_chat(chat_id)
    title = escape(chat.title or "группа")
    await message.answer(f"🏛 <b>GAME CONTROL</b>\nГруппа: <b>{title}</b>\n\nВыберите игру:", reply_markup=home_kb(chat_id))
    return True


@router.callback_query(F.data.startswith("ta:"))
async def panel_callback(cb: CallbackQuery, bot):
    if not cb.from_user or not cb.message or cb.message.chat.type != "private":
        await cb.answer("Откройте панель в личном чате с ботом.", show_alert=True)
        return
    session = get_session(cb.from_user.id)
    if not session or not await verify_admin(bot, session["chat_id"], cb.from_user.id):
        await cb.answer("Нет доступа к панели.", show_alert=True)
        return
    parts = cb.data.split(":")
    action = parts[1]
    if action == "home":
        set_session(cb.from_user.id, session["chat_id"])
        await cb.message.edit_text("🏛 <b>GAME CONTROL</b>\nВыберите игру:", reply_markup=home_kb(session["chat_id"]))
        await cb.answer()
        return
    if action == "game":
        game_type = parts[2]
        if game_type not in GAME_LABELS:
            await cb.answer("Неизвестная игра", show_alert=True); return
        set_session(cb.from_user.id, session["chat_id"], game_type)
        await cb.message.edit_text(render_settings(session["chat_id"], game_type), reply_markup=settings_kb(game_type))
        await cb.answer()
        return
    if action == "winner_list":
        with db() as c:
            game = c.execute(
                "SELECT id FROM games WHERE chat_id=? AND status='registration' ORDER BY id DESC LIMIT 1",
                (session["chat_id"],)
            ).fetchone()
            if not game:
                await cb.answer("Сначала создайте рулетку и зарегистрируйте участников.", show_alert=True)
                return
            players = c.execute(
                "SELECT user_id,full_name,username FROM game_players WHERE game_id=? AND alive=1 ORDER BY joined_at",
                (game["id"],)
            ).fetchall()
            preset = c.execute("SELECT user_id FROM game_winner_preset WHERE game_id=?", (game["id"],)).fetchone()
        if len(players) < 2:
            await cb.answer("Нужно минимум два зарегистрированных участника.", show_alert=True)
            return
        rows = []
        for player in players:
            label = player["full_name"] + (f" (@{player['username']})" if player["username"] else "")
            if preset and preset["user_id"] == player["user_id"]:
                label = "✅ " + label
            rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"ta:winner_set:{game['id']}:{player['user_id']}")])
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="ta:game:roulette")])
        await cb.message.edit_text(
            f"🏆 <b>Предустановка победителя рулетки #{game['id']}</b>\n"
            "Выберите участника. Он останется в игре до финала и станет победителем.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
        await cb.answer()
        return
    if action == "winner_set":
        game_id, user_id = int(parts[2]), int(parts[3])
        with db() as c:
            game = c.execute("SELECT id FROM games WHERE id=? AND chat_id=? AND status='registration'",
                             (game_id, session["chat_id"])).fetchone()
            player = c.execute("SELECT user_id FROM game_players WHERE game_id=? AND user_id=? AND alive=1",
                               (game_id, user_id)).fetchone()
            if not game or not player:
                await cb.answer("Игра или участник уже недоступны.", show_alert=True)
                return
            c.execute("INSERT INTO game_winner_preset(game_id,user_id) VALUES(?,?) "
                      "ON CONFLICT(game_id) DO UPDATE SET user_id=excluded.user_id", (game_id, user_id))
            selected = c.execute("SELECT full_name FROM game_players WHERE game_id=? AND user_id=?",
                                 (game_id, user_id)).fetchone()
        await cb.message.edit_text(
            f"✅ Предустановка победителя сохранена: <b>{escape(selected['full_name'])}</b>\\n"
            "Он не будет выбывать и останется победителем. Настройка видна только администраторам.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="♻️ Снять предустановку", callback_data="ta:winner_clear")],
                [InlineKeyboardButton(text="⬅️ К настройкам рулетки", callback_data="ta:game:roulette")]
            ])
        )
        await cb.answer("Победитель задан.")
        return
    if action == "winner_clear":
        with db() as c:
            game = c.execute("SELECT id FROM games WHERE chat_id=? AND status='registration' ORDER BY id DESC LIMIT 1",
                             (session["chat_id"],)).fetchone()
            if game:
                c.execute("DELETE FROM game_winner_preset WHERE game_id=?", (game["id"],))
        await cb.answer("Предустановка снята." if game else "Нет активной регистрации.")
        await cb.message.edit_text(render_settings(session["chat_id"], "roulette"),
                                   reply_markup=settings_kb("roulette"))
        return
    if action == "edit":
        game_type, field = parts[2], parts[3]
        if game_type not in GAME_LABELS or field not in SETTING_LABELS:
            await cb.answer("Неизвестная настройка", show_alert=True); return
        set_session(cb.from_user.id, session["chat_id"], game_type, field)
        if field == "eliminate_count":
            row, _ = get_settings(session["chat_id"], game_type)
            current = row["eliminate_count"] if row else 1
            text = (f"{SETTING_LABELS[field]}\n\nСейчас: {current}\n"
                    "Отправьте одно значение: 1, 2, 3, 5 или 10.")
        elif field == "jokes":
            _, jokes = get_settings(session["chat_id"], game_type)
            lines = [f"{j['id']}. {escape(j['joke_text'])}" for j in jokes]
            text = ("😂 <b>Игровые шутки и реплики</b>\n\n" + ("\n".join(lines) if lines else "Список пока пуст.") +
                    "\n\nОтправьте новое сообщение, чтобы добавить реплику. Для удаления отправьте: удалить ID")
        else:
            row, _ = get_settings(session["chat_id"], game_type)
            current = row[field] if row else ""
            text = (f"{SETTING_LABELS[field]}\n\nТекущее значение:\n{escape(current) if current else 'Не задано'}\n\n"
                    "Отправьте новое значение одним сообщением. Чтобы очистить поле, отправьте —")
        back = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"ta:game:{game_type}")]])
        await cb.message.edit_text(text, reply_markup=back)
        await cb.answer()
        return
    await cb.answer()


@router.message(F.chat.type == "private", F.text, ~F.text.startswith("/"))
async def panel_text_input(message: Message, bot):
    if not message.from_user:
        return
    session = get_session(message.from_user.id)
    if not session or not session["state"] or not session["game_type"]:
        return
    if not await verify_admin(bot, session["chat_id"], message.from_user.id):
        set_session(message.from_user.id, session["chat_id"], None, None)
        await message.answer("⛔ Доступ закрыт: вы больше не администратор этой группы.")
        return
    value = (message.text or "").strip()
    game_type, field, chat_id = session["game_type"], session["state"], session["chat_id"]
    if field == "jokes":
        if value.lower().startswith("удалить "):
            try:
                joke_id = int(value.split(maxsplit=1)[1])
            except (ValueError, IndexError):
                await message.answer("Формат удаления: удалить ID")
                return
            with db() as c:
                cur = c.execute("DELETE FROM turan_game_jokes WHERE id=? AND chat_id=? AND game_type=?",
                                (joke_id, chat_id, game_type))
            await message.answer("Реплика удалена." if cur.rowcount else "Реплика не найдена.")
        else:
            if len(value) > 700:
                await message.answer("Слишком длинная реплика. Максимум 700 символов.")
                return
            with db() as c:
                c.execute("INSERT INTO turan_game_jokes(chat_id,game_type,joke_text) VALUES(?,?,?)",
                          (chat_id, game_type, value))
            await message.answer("✅ Реплика добавлена.")
    else:
        if field == "eliminate_count":
            try:
                count = int(value)
            except ValueError:
                await message.answer("Введите число: 1, 2, 3, 5 или 10.")
                return
            if count not in (1, 2, 3, 5, 10):
                await message.answer("Допустимые значения: 1, 2, 3, 5 или 10.")
                return
            with db() as c:
                c.execute("""INSERT INTO turan_game_settings(chat_id,game_type,eliminate_count) VALUES(?,?,?)
                ON CONFLICT(chat_id,game_type) DO UPDATE SET eliminate_count=excluded.eliminate_count""",
                          (chat_id, game_type, count))
                c.execute("UPDATE games SET eliminate_count=? WHERE chat_id=? AND status='registration'",
                          (count, chat_id))
        else:
            if len(value) > 3500:
                await message.answer("Текст слишком длинный. Максимум 3500 символов.")
                return
            if value == "—":
                value = ""
            with db() as c:
                c.execute("""INSERT INTO turan_game_settings(chat_id,game_type,{field}) VALUES(?,?,?)
                ON CONFLICT(chat_id,game_type) DO UPDATE SET {field}=excluded.{field}""".format(field=field),
                          (chat_id, game_type, value))
        await message.answer("✅ Настройка сохранена.")
    set_session(message.from_user.id, chat_id, game_type, field)
    await message.answer(render_settings(chat_id, game_type), reply_markup=settings_kb(game_type))


def get_public_blurb(chat_id, game_type):
    row, _ = get_settings(chat_id, game_type)
    if not row:
        return ""
    parts = []
    if row["rules"]:
        parts.append("📜 <b>Правила:</b>\n" + escape(row["rules"]))
    if row["sponsor"]:
        parts.append("🤝 <b>Спонсор:</b>\n" + escape(row["sponsor"]))
    if row["welcome"]:
        parts.append(escape(row["welcome"]))
    return "\n\n".join(parts)


def get_custom_text(chat_id, game_type, field):
    if field not in ("welcome", "round_text", "winner_text"):
        return ""
    row, _ = get_settings(chat_id, game_type)
    return (row[field] or "") if row else ""


def take_game_joke(chat_id, game_id, game_type):
    """Return one random unused line for this game; never repeats within a game."""
    import random
    with db() as c:
        rows = c.execute("""SELECT id,joke_text FROM turan_game_jokes
            WHERE chat_id=? AND game_type=? AND id NOT IN
            (SELECT joke_id FROM turan_game_joke_usage WHERE game_id=?)""",
                         (chat_id, game_type, game_id)).fetchall()
        if not rows:
            return ""
        chosen = random.choice(rows)
        c.execute("INSERT OR IGNORE INTO turan_game_joke_usage(game_id,joke_id) VALUES(?,?)",
                  (game_id, chosen["id"]))
        return chosen["joke_text"]


def get_eliminate_count(chat_id):
    row, _ = get_settings(chat_id, "roulette")
    try:
        value = int(row["eliminate_count"]) if row else 1
    except (TypeError, ValueError):
        value = 1
    return value if value in (1, 2, 3, 5, 10) else 1
