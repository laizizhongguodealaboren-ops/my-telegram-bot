import asyncio
import logging
import random
import aiosqlite
from datetime import datetime, date, timedelta
from typing import Optional
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest

# Токен бота
import os
TOKEN = os.getenv("BOT_TOKEN", "")

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ID администраторов
ADMIN_IDS = [6520625752]  # ID @CMEPTb_STYDEHTOK
ADMIN_USERNAMES = ["CMEPTb_STYDEHTOK", "Blek0Wolf"]

# Константы
BONUS_COOLDOWN = timedelta(days=1)
PROMO_COOLDOWN = timedelta(days=1)

# Состояния FSM
class PaymentStates(StatesGroup):
    choosing_method = State()
    entering_amount = State()

class GameStates(StatesGroup):
    gold_choosing = State()
    mines_playing = State()
    tower_choosing = State()

# Класс для работы с базой данных
class Database:
    def __init__(self, db_path: str = "casino_bot.db"):
        self.db_path = db_path

    @asynccontextmanager
    async def get_connection(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        async with aiosqlite.connect(self.db_path) as conn:
            conn.row_factory = aiosqlite.Row
            yield conn

    async def init_db(self) -> None:
        async with self.get_connection() as conn:
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    balance INTEGER DEFAULT 0,
                    last_bonus DATE,
                    last_promo DATE,
                    status TEXT DEFAULT 'user',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS games (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    game_type TEXT,
                    bet INTEGER,
                    win INTEGER,
                    result TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS promos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE,
                    amount INTEGER,
                    max_uses INTEGER,
                    used_count INTEGER DEFAULT 0,
                    created_by INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP
                )
            ''')
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS promo_uses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    promo_id INTEGER,
                    user_id INTEGER,
                    used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (promo_id) REFERENCES promos (id)
                )
            ''')
            await conn.execute('CREATE INDEX IF NOT EXISTS idx_promos_code ON promos(code)')
            await conn.execute('CREATE INDEX IF NOT EXISTS idx_promo_uses_user ON promo_uses(user_id)')
            await conn.execute('CREATE INDEX IF NOT EXISTS idx_promo_uses_promo ON promo_uses(promo_id)')
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS payment_round_robin (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    admin_username TEXT,
                    payment_type TEXT,
                    last_used TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            await conn.execute('''
                CREATE TABLE IF NOT EXISTS payment_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payment_id TEXT UNIQUE,
                    user_id INTEGER,
                    coins INTEGER,
                    payment_type TEXT,
                    admin_username TEXT,
                    status TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            try:
                await conn.execute('ALTER TABLE payment_requests ADD COLUMN admin_username TEXT')
            except Exception:
                pass
            await conn.commit()

    async def get_user(self, user_id: int) -> Optional[dict]:
        async with self.get_connection() as conn:
            cursor = await conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def create_user(self, user_id: int, username: str | None, first_name: str) -> None:
        async with self.get_connection() as conn:
            await conn.execute(
                "INSERT OR IGNORE INTO users (user_id, username, first_name, balance) VALUES (?, ?, ?, ?)",
                (user_id, username, first_name, 0)
            )
            await conn.commit()

    async def update_balance(self, user_id: int, amount: int) -> int:
        async with self.get_connection() as conn:
            await conn.execute(
                "UPDATE users SET balance = balance + ? WHERE user_id = ?",
                (amount, user_id)
            )
            await conn.commit()
            cursor = await conn.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_balance(self, user_id: int) -> int:
        user = await self.get_user(user_id)
        return user['balance'] if user else 0

    async def add_game_log(self, user_id: int, game_type: str, bet: int, win: int, result: str) -> None:
        async with self.get_connection() as conn:
            await conn.execute(
                "INSERT INTO games (user_id, game_type, bet, win, result) VALUES (?, ?, ?, ?, ?)",
                (user_id, game_type, bet, win, result)
            )
            await conn.commit()

    async def get_user_games_count(self, user_id: int) -> int:
        async with self.get_connection() as conn:
            cursor = await conn.execute("SELECT COUNT(*) FROM games WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_user_promo_uses_count(self, user_id: int) -> int:
        async with self.get_connection() as conn:
            cursor = await conn.execute("SELECT COUNT(*) FROM promo_uses WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_last_games(self, game_type: str, limit: int = 10) -> list[dict]:
        async with self.get_connection() as conn:
            cursor = await conn.execute('''
                SELECT users.username, users.first_name, games.* FROM games
                JOIN users ON games.user_id = users.user_id
                WHERE game_type = ? ORDER BY games.created_at DESC LIMIT ?
            ''', (game_type, limit))
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_top_balance(self, limit: int = 10) -> list[dict]:
        async with self.get_connection() as conn:
            cursor = await conn.execute(
                "SELECT username, first_name, balance FROM users ORDER BY balance DESC LIMIT ?", (limit,)
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def update_bonus_time(self, user_id: int) -> None:
        async with self.get_connection() as conn:
            await conn.execute(
                "UPDATE users SET last_bonus = ? WHERE user_id = ?",
                (date.today().isoformat(), user_id)
            )
            await conn.commit()

    async def can_claim_bonus(self, user_id: int) -> bool:
        async with self.get_connection() as conn:
            cursor = await conn.execute("SELECT last_bonus FROM users WHERE user_id = ?", (user_id,))
            row = await cursor.fetchone()
            if not row or not row[0]:
                return True
            return date.fromisoformat(row[0]) < date.today()

    async def create_promo(self, code: str, amount: int, max_uses: int, created_by: int, expires_days: int = 30) -> bool:
        try:
            async with self.get_connection() as conn:
                expires_at = (datetime.now() + timedelta(days=expires_days)).isoformat()
                await conn.execute(
                    "INSERT INTO promos (code, amount, max_uses, created_by, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (code.upper(), amount, max_uses, created_by, expires_at)
                )
                await conn.commit()
                return True
        except aiosqlite.IntegrityError:
            return False

    async def use_promo(self, code: str, user_id: int) -> Optional[int]:
        async with self.get_connection() as conn:
            cursor = await conn.execute('''
                SELECT p.* FROM promos p
                JOIN promo_uses pu ON p.id = pu.promo_id
                WHERE p.code = ? AND pu.user_id = ?
            ''', (code.upper(), user_id))
            if await cursor.fetchone():
                return None
            cursor = await conn.execute(
                "SELECT id, amount FROM promos WHERE code = ? AND used_count < max_uses AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)",
                (code.upper(),)
            )
            promo_row = await cursor.fetchone()
            if not promo_row:
                return None
            promo_id, amount = promo_row
            await conn.execute("UPDATE promos SET used_count = used_count + 1 WHERE id = ?", (promo_id,))
            await conn.execute("INSERT INTO promo_uses (promo_id, user_id) VALUES (?, ?)", (promo_id, user_id))
            await conn.commit()
            return amount

    async def get_all_promos(self, include_used: bool = False) -> list[dict]:
        async with self.get_connection() as conn:
            if include_used:
                cursor = await conn.execute("SELECT * FROM promos ORDER BY created_at DESC")
            else:
                cursor = await conn.execute(
                    "SELECT * FROM promos WHERE used_count < max_uses AND (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP) ORDER BY created_at DESC"
                )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_promo_stats(self, code: str) -> Optional[dict]:
        async with self.get_connection() as conn:
            cursor = await conn.execute('''
                SELECT p.*, COUNT(pu.id) as total_uses, GROUP_CONCAT(pu.user_id) as users
                FROM promos p
                LEFT JOIN promo_uses pu ON p.id = pu.promo_id
                WHERE p.code = ?
                GROUP BY p.id
            ''', (code.upper(),))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_next_admin(self, payment_type: str) -> str:
        async with self.get_connection() as conn:
            cursor = await conn.execute(
                "SELECT admin_username FROM payment_round_robin WHERE payment_type = ? ORDER BY last_used DESC LIMIT 1",
                (payment_type,)
            )
            row = await cursor.fetchone()
            if not row:
                next_admin = ADMIN_USERNAMES[0]
            else:
                last_admin = row[0]
                try:
                    last_index = ADMIN_USERNAMES.index(last_admin)
                    next_admin = ADMIN_USERNAMES[(last_index + 1) % len(ADMIN_USERNAMES)]
                except ValueError:
                    next_admin = ADMIN_USERNAMES[0]
            await conn.execute(
                "INSERT OR REPLACE INTO payment_round_robin (admin_username, payment_type, last_used) VALUES (?, ?, CURRENT_TIMESTAMP)",
                (next_admin, payment_type)
            )
            await conn.commit()
            return next_admin

    async def get_payment_request(self, payment_id: str) -> Optional[dict]:
        async with self.get_connection() as conn:
            cursor = await conn.execute("SELECT * FROM payment_requests WHERE payment_id = ?", (payment_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_payment_status(self, payment_id: str, status: str) -> None:
        async with self.get_connection() as conn:
            await conn.execute("UPDATE payment_requests SET status = ? WHERE payment_id = ?", (status, payment_id))
            await conn.commit()


# Инициализация
bot = Bot(token=TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
db = Database()

# Вспомогательные функции
def get_win_chance() -> bool:
    return random.random() < 0.4

def format_number(num: int) -> str:
    if num >= 1_000_000:
        return f"{num/1_000_000:.1f}M"
    if num >= 1_000:
        return f"{num/1_000:.1f}K"
    return str(num)

def get_bonus_amount() -> int:
    r = random.random()
    if r < 0.5:
        return random.randint(1000, 9999)
    if r < 0.8:
        return random.randint(10000, 49999)
    if r < 0.95:
        return random.randint(50000, 79999)
    return random.randint(80000, 100000)

def is_admin(user_id: int, username: str | None) -> bool:
    return user_id in ADMIN_IDS or (username and username in ADMIN_USERNAMES)


# ═══════════════════════════════════════════════════
# /give — выдача коинов пользователю (только админ)
# Использование: /give @username 50000
# ═══════════════════════════════════════════════════

@dp.message(Command("give"))
async def cmd_give(message: Message, command: CommandObject) -> None:
    user_id = message.from_user.id
    username = message.from_user.username

    if not is_admin(user_id, username):
        await message.answer("❌ У вас нет прав для этой команды")
        return

    if not command.args:
        await message.answer(
            "❌ Использование: /give @username 50000\n"
            "Можно вводить любое количество коинов"
        )
        return

    parts = command.args.strip().split()
    if len(parts) != 2:
        await message.answer("❌ Пример: /give @username 50000")
        return

    target_username = parts[0].lstrip('@')

    try:
        coins = int(parts[1])
        if coins <= 0:
            await message.answer("❌ Количество коинов должно быть положительным")
            return
    except ValueError:
        await message.answer("❌ Количество коинов должно быть числом")
        return

    async with db.get_connection() as conn:
        cursor = await conn.execute(
            "SELECT user_id, username, first_name FROM users WHERE username = ?",
            (target_username,)
        )
        target_user = await cursor.fetchone()

    if not target_user:
        await message.answer(f"❌ Пользователь @{target_username} не найден в базе данных")
        return

    target_id = target_user['user_id']
    target_name = target_user['username'] or target_user['first_name']

    new_balance = await db.update_balance(target_id, coins)

    # Уведомляем пользователя
    try:
        await bot.send_message(
            chat_id=target_id,
            text=(
                f"💰 Администратор выдал вам {format_number(coins)} коинов!\n"
                f"💳 Ваш новый баланс: {format_number(new_balance)}"
            )
        )
    except TelegramBadRequest:
        pass

    await message.answer(
        f"✅ Готово!\n"
        f"👤 Пользователь: @{target_name}\n"
        f"💰 Выдано: {format_number(coins)} коинов\n"
        f"💳 Новый баланс: {format_number(new_balance)}"
    )


# ═══════════════════════════════════════════════════
# ОСНОВНЫЕ КОМАНДЫ
# ═══════════════════════════════════════════════════

@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    user = message.from_user
    await db.create_user(user.id, user.username, user.first_name)

    text = (
        f"🎉 Добро пожаловать, {user.first_name}!\n\n"
        "🎮 Играть в различные и разнообразные игры\n"
        "➕ Добавь бота в чат чтобы играть\n"
        "🤝 А также просто находить новых друзей в нашем чатике\n"
        "🎲 Во что будешь играть первым?"
    )

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📺 Канал", url="https://t.me/CookieLd1"),
            InlineKeyboardButton(text="💬 Чат", url="https://t.me/CookieLd1chat")
        ],
        [InlineKeyboardButton(text="❓ Помощь", url="https://t.me/CookieLd1help_bot")]
    ])
    await message.answer(text, reply_markup=keyboard)

@dp.message(Command("balance"))
async def cmd_balance(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    balance = await db.get_balance(message.from_user.id)
    await message.answer(f"💰 Ваш баланс: {format_number(balance)}")

@dp.message(Command("profile"))
async def cmd_profile(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id
    user = await db.get_user(user_id)

    if not user:
        await message.answer("❌ Профиль не найден")
        return

    username = user['username'] or user['first_name']
    games_count = await db.get_user_games_count(user_id)
    promo_uses = await db.get_user_promo_uses_count(user_id)

    await message.answer(
        f"👤 Привет, {username}!\n\n"
        f"💰 Ваш баланс: {format_number(user['balance'])}\n"
        f"🎮 Игр сыграно: {games_count}\n"
        f"🎫 Промокодов активировано: {promo_uses}"
    )

@dp.message(Command("transfer"))
async def cmd_transfer(message: Message, command: CommandObject) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id
    user = await db.get_user(user_id)

    if not user:
        await message.answer("❌ Ваш профиль не найден")
        return

    if not command.args:
        await message.answer("❌ Пример: /transfer 1000 @username")
        return

    args = command.args.split()
    if len(args) != 2:
        await message.answer("❌ Пример: /transfer 1000 @username")
        return

    try:
        amount = int(args[0])
        if amount <= 0:
            await message.answer("❌ Сумма должна быть положительной")
            return

        recipient_username = args[1].strip('@')
        balance = await db.get_balance(user_id)

        if balance < amount:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        async with db.get_connection() as conn:
            cursor = await conn.execute(
                "SELECT user_id, username, first_name FROM users WHERE username = ?",
                (recipient_username,)
            )
            recipient = await cursor.fetchone()

            if not recipient:
                cursor = await conn.execute(
                    "SELECT user_id, username, first_name FROM users WHERE username LIKE ?",
                    (f"%{recipient_username}%",)
                )
                recipients = await cursor.fetchall()
                if not recipients:
                    await message.answer(f"❌ Пользователь @{recipient_username} не найден")
                    return
                recipient = recipients[0]

        recipient_id = recipient['user_id']
        recipient_name = recipient['username'] or recipient['first_name']

        if user_id == recipient_id:
            await message.answer("❌ Нельзя перевести баланс себе")
            return

        await db.update_balance(user_id, -amount)
        await db.update_balance(recipient_id, amount)

        try:
            await bot.send_message(
                chat_id=recipient_id,
                text=f"🎁 Вы получили {format_number(amount)} коинов от @{user['username'] or user['first_name']}"
            )
        except TelegramBadRequest:
            pass

        await message.answer(
            f"✅ Успешно переведено {format_number(amount)} коинов\n"
            f"Получатель: @{recipient_name}\n"
            f"💳 Ваш новый баланс: {format_number(await db.get_balance(user_id))}"
        )
    except ValueError:
        await message.answer("❌ Сумма должна быть числом")

@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "🎮 Доступные игры:\n\n"
        "🎲 /ruletka <ставка> <число/диапазон> - Игра в рулетку\n"
        "💣 /mines <ставка> <количество мин> - Игра в мины\n"
        "🎲 /cube <ставка> [больше/меньше/число] - Игра в кубик\n"
        "👑 /gold <ставка> - Игра Золото\n"
        "🏰 /tower <ставка> - Игра Башня\n"
        "💰 /pay - Пополнить баланс\n"
        "🎫 /promo <код> - Активировать промокод\n"
        "👤 /profile - Показать ваш профиль\n"
        "🔄 /transfer <сумма> <никнейм> - Передать баланс другому игроку\n\n"
        "💡 Используйте 'фулл' или 'поставить все' вместо ставки, чтобы поставить весь баланс!\n"
        "Пример: /ruletka фулл 7"
    )


# ═══════════════════════════════════════════════════
# ИГРЫ
# ═══════════════════════════════════════════════════

@dp.message(Command("ruletka"))
async def cmd_ruletka(message: Message, command: CommandObject) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id

    if not command.args:
        await message.answer(
            "❌ Команда введена не правильно!\n"
            "Пример: /ruletka 1000 7\n"
            "Пример: /ruletka 500 1-12\n"
            "Пример: /ruletka фулл 7"
        )
        return

    args = command.args.split()
    if len(args) != 2:
        await message.answer("❌ Пример: /ruletka 1000 7")
        return

    try:
        if args[0].lower() in ["фулл", "поставить все"]:
            bet = await db.get_balance(user_id)
            if bet <= 0:
                await message.answer("❌ У вас нет средств для ставки!")
                return
        else:
            bet = int(args[0])
            if bet <= 0:
                await message.answer("❌ Ставка должна быть положительным числом")
                return

        balance = await db.get_balance(user_id)
        if balance < bet:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        bet_type = args[1]
        result_number = random.randint(0, 36)
        win = False

        if '-' in bet_type:
            try:
                start, end = map(int, bet_type.split('-'))
                if 0 <= start <= end <= 36:
                    win = (start <= result_number <= end)
                else:
                    await message.answer("❌ Неправильный диапазон (0-36)")
                    return
            except ValueError:
                await message.answer("❌ Неправильный формат диапазона")
                return
        else:
            try:
                number = int(bet_type)
                if 0 <= number <= 36:
                    win = (result_number == number)
                else:
                    await message.answer("❌ Число должно быть от 0 до 36")
                    return
            except ValueError:
                await message.answer("❌ Неправильный формат числа")
                return

        if win:
            winnings = bet * 2
            new_balance = await db.update_balance(user_id, winnings)
            await db.add_game_log(user_id, 'ruletka', bet, winnings, f'win:{result_number}')
            await message.answer(
                f"🎉 Выигрыш! Выпало число {result_number}\n"
                f"💰 Вы получили: {format_number(winnings)}\n"
                f"💳 Новый баланс: {format_number(new_balance)}"
            )
        else:
            new_balance = await db.update_balance(user_id, -bet)
            await db.add_game_log(user_id, 'ruletka', bet, 0, f'lose:{result_number}')
            await message.answer(
                f"😢 Проигрыш! Выпало число {result_number}\n"
                f"💸 Вы потеряли: {format_number(bet)}\n"
                f"💳 Новый баланс: {format_number(new_balance)}"
            )
    except ValueError:
        await message.answer("❌ Ставка должна быть числом")

@dp.message(Command("mines"))
async def cmd_mines(message: Message, command: CommandObject, state: FSMContext) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id

    if not command.args:
        await message.answer("❌ Пример: /mines 1000 3")
        return

    args = command.args.split()
    if len(args) != 2:
        await message.answer("❌ Пример: /mines 1000 3")
        return

    try:
        if args[0].lower() in ["весь", "поставить все", "фулл"]:
            bet = await db.get_balance(user_id)
            if bet <= 0:
                await message.answer("❌ У вас нет средств для ставки!")
                return
        else:
            bet = int(args[0])
            if bet <= 0:
                await message.answer("❌ Ставка должна быть положительным числом")
                return

        mines_count = int(args[1])
        if mines_count < 1 or mines_count > 24:
            await message.answer("❌ Количество мин должно быть от 1 до 24")
            return

        balance = await db.get_balance(user_id)
        if balance < bet:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        field = ['💎'] * 25
        mine_positions = random.sample(range(25), mines_count)

        await state.update_data(game_data={
            'user_id': user_id, 'bet': bet, 'mines_count': mines_count,
            'mine_positions': mine_positions, 'field': field, 'opened_cells': []
        })
        await state.set_state(GameStates.mines_playing)

        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{i+1}", callback_data=f"mines_open_{i}") for i in range(row*5, row*5+5)]
            for row in range(5)
        ])
        await message.answer(
            f"💣 Игра в Мины!\n\nКоличество мин: {mines_count}\nВыберите клетку для открытия (1-25):",
            reply_markup=keyboard
        )
    except ValueError:
        await message.answer("❌ Ставка и количество мин должны быть числами")

@dp.message(Command("cube"))
async def cmd_cube(message: Message, command: CommandObject) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id

    if not command.args:
        await message.answer(
            "❌ Пример: /cube 1000 больше\n"
            "Пример: /cube 1000 меньше\n"
            "Пример: /cube 1000 3"
        )
        return

    args = command.args.split()
    if len(args) != 2:
        await message.answer("❌ Пример: /cube 1000 больше")
        return

    try:
        if args[0].lower() in ["весь", "поставить все", "фулл"]:
            bet = await db.get_balance(user_id)
            if bet <= 0:
                await message.answer("❌ У вас нет средств для ставки!")
                return
        else:
            bet = int(args[0])
            if bet <= 0:
                await message.answer("❌ Ставка должна быть положительным числом")
                return

        balance = await db.get_balance(user_id)
        if balance < bet:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        bet_type = args[1].lower()
        dice_result = random.randint(1, 6)
        win = False

        if bet_type == "больше":
            win = (dice_result > 3)
        elif bet_type == "меньше":
            win = (dice_result < 3)
        else:
            try:
                number = int(bet_type)
                if 1 <= number <= 6:
                    win = (dice_result == number)
                else:
                    await message.answer("❌ Число должно быть от 1 до 6")
                    return
            except ValueError:
                await message.answer("❌ Неправильный тип ставки")
                return

        if win:
            winnings = bet * 2
            new_balance = await db.update_balance(user_id, winnings)
            await db.add_game_log(user_id, 'cube', bet, winnings, f'win:{dice_result}')
            await message.answer(
                f"🎲 Выпало: {dice_result}\n"
                f"🎉 Выигрыш! Вы получили: {format_number(winnings)}\n"
                f"💳 Новый баланс: {format_number(new_balance)}"
            )
        else:
            new_balance = await db.update_balance(user_id, -bet)
            await db.add_game_log(user_id, 'cube', bet, 0, f'lose:{dice_result}')
            await message.answer(
                f"🎲 Выпало: {dice_result}\n"
                f"😢 Проигрыш! Вы потеряли: {format_number(bet)}\n"
                f"💳 Новый баланс: {format_number(new_balance)}"
            )
    except ValueError:
        await message.answer("❌ Ставка должна быть числом")

@dp.message(Command("gold"))
async def cmd_gold(message: Message, command: CommandObject, state: FSMContext) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id

    if not command.args:
        await message.answer("❌ Пример: /gold 1000")
        return

    args = command.args.split()
    if len(args) != 1:
        await message.answer("❌ Пример: /gold 1000")
        return

    try:
        if args[0].lower() in ["весь", "поставить все", "фулл"]:
            bet = await db.get_balance(user_id)
            if bet <= 0:
                await message.answer("❌ У вас нет средств для ставки!")
                return
        else:
            bet = int(args[0])
            if bet <= 0:
                await message.answer("❌ Ставка должна быть положительным числом")
                return

        balance = await db.get_balance(user_id)
        if balance < bet:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        rows = [
            ['🟨', '🟫', '🟨', '🟫', '🟨'],
            ['🟫', '🟨', '🟫', '🟨', '🟫']
        ]
        correct_row = random.randint(0, 1)

        await state.update_data(game_data={'user_id': user_id, 'bet': bet, 'correct_row': correct_row, 'rows': rows})
        await state.set_state(GameStates.gold_choosing)

        display = '\n'.join([''.join(row) for row in rows])
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="Ряд 1", callback_data="gold_choose_0"),
                InlineKeyboardButton(text="Ряд 2", callback_data="gold_choose_1")
            ],
            [InlineKeyboardButton(text="💰 Забрать выигрыш", callback_data="gold_cashout")]
        ])
        await message.answer(
            f"🎯 Игра Золото!\n\nПоле:\n{display}\n\n"
            f"Выберите правильный ряд, чтобы выиграть {format_number(bet * 2)} коинов!",
            reply_markup=keyboard
        )
    except ValueError:
        await message.answer("❌ Ставка должна быть числом")

@dp.message(Command("tower"))
async def cmd_tower(message: Message, command: CommandObject, state: FSMContext) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id

    if not command.args:
        await message.answer("❌ Пример: /tower 1000")
        return

    args = command.args.split()
    if len(args) != 1:
        await message.answer("❌ Пример: /tower 1000")
        return

    try:
        if args[0].lower() in ["весь", "поставить все", "фулл"]:
            bet = await db.get_balance(user_id)
            if bet <= 0:
                await message.answer("❌ У вас нет средств для ставки!")
                return
        else:
            bet = int(args[0])
            if bet <= 0:
                await message.answer("❌ Ставка должна быть положительным числом")
                return

        balance = await db.get_balance(user_id)
        if balance < bet:
            await message.answer(f"❌ Недостаточно средств! Ваш баланс: {format_number(balance)}")
            return

        tower_display = [['⬜'] * 5 for _ in range(5)]
        # По 2 уникальных ловушки на каждый из 5 этажей
        wrong_positions = []
        for f in range(5):
            traps = random.sample(range(5), 2)
            for t in traps:
                wrong_positions.append((f, t))

        await state.update_data(game_data={
            'user_id': user_id, 'bet': bet, 'tower': tower_display,
            'wrong_positions': wrong_positions, 'current_floor': 0, 'opened_cells': []
        })
        await state.set_state(GameStates.tower_choosing)

        keyboard = build_tower_keyboard(0, tower_display, [])
        await message.answer(
            f"🏰 Башня — этаж 1 из 5\n"
            f"💰 Множитель за каждый этаж: 1x → 2x → 3x → 4x → 5x\n"
            f"Выберите одну из 5 кнопок:",
            reply_markup=keyboard
        )
    except ValueError:
        await message.answer("❌ Ставка должна быть числом")

@dp.message(Command("log"))
async def cmd_log(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    games = await db.get_last_games('ruletka', 10)
    if not games:
        await message.answer("📊 История игр пуста")
        return
    text = "📊 Последние 10 игр в рулетку:\n\n"
    for game in games:
        username = game['username'] or game['first_name']
        win_text = f"+{format_number(game['win'])}" if game['win'] > 0 else f"-{format_number(game['bet'])}"
        text += f"👤 {username}: {win_text} ({game['result']})\n"
    await message.answer(text)

@dp.message(Command("topbalance"))
async def cmd_top_balance(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    top_users = await db.get_top_balance(10)
    if not top_users:
        await message.answer("🏆 Топ пользователей пуст")
        return
    text = "🏆 Топ 10 по балансу:\n\n"
    for i, user in enumerate(top_users, 1):
        username = user['username'] or user['first_name']
        text += f"{i}. {username}: {format_number(user['balance'])}\n"
    await message.answer(text)

@dp.message(Command("bonus"))
async def cmd_bonus(message: Message) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id
    if not await db.can_claim_bonus(user_id):
        await message.answer("❌ Вы уже получили бонус сегодня! Приходите завтра.")
        return
    bonus_amount = get_bonus_amount()
    new_balance = await db.update_balance(user_id, bonus_amount)
    await db.update_bonus_time(user_id)
    await message.answer(
        f"🎁 Поздравляем! Вы получили бонус: {format_number(bonus_amount)}\n"
        f"💳 Новый баланс: {format_number(new_balance)}"
    )


# ═══════════════════════════════════════════════════
# ПРОМОКОДЫ
# ═══════════════════════════════════════════════════

@dp.message(Command("createpromo"))
async def cmd_create_promo(message: Message, command: CommandObject) -> None:
    user_id = message.from_user.id
    username = message.from_user.username
    if not is_admin(user_id, username):
        await message.answer("❌ У вас нет прав на создание промокодов")
        return
    if not command.args:
        await message.answer("❌ Пример: /createpromo SUMMER2024 10000 10")
        return
    args = command.args.split()
    if len(args) != 3:
        await message.answer("❌ Пример: /createpromo SUMMER2024 10000 10")
        return
    code = args[0].upper()
    try:
        amount = int(args[1])
        max_uses = int(args[2])
        if amount <= 0:
            await message.answer("❌ Сумма коинов должна быть положительной")
            return
        if max_uses <= 0 or max_uses > 1000:
            await message.answer("❌ Количество активаций должно быть от 1 до 1000")
            return
    except ValueError:
        await message.answer("❌ Сумма и количество активаций должны быть числами")
        return
    success = await db.create_promo(code, amount, max_uses, user_id)
    if success:
        await message.answer(
            f"✅ Промокод {code} создан!\n"
            f"💰 Сумма: {format_number(amount)}\n"
            f"👥 Количество активаций: {max_uses}\n"
            f"📅 Срок действия: 30 дней"
        )
    else:
        await message.answer(f"❌ Промокод {code} уже существует")

@dp.message(Command("promo"))
async def cmd_use_promo(message: Message, command: CommandObject) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    user_id = message.from_user.id
    if not command.args:
        await message.answer("❌ Пример: /promo SUMMER2024")
        return
    args = command.args.split()
    if len(args) != 1:
        await message.answer("❌ Пример: /promo SUMMER2024")
        return
    code = args[0].upper()
    amount = await db.use_promo(code, user_id)
    if amount:
        new_balance = await db.update_balance(user_id, amount)
        await message.answer(
            f"✅ Промокод {code} активирован!\n"
            f"💰 Вы получили: {format_number(amount)}\n"
            f"💳 Новый баланс: {format_number(new_balance)}"
        )
    else:
        await message.answer("❌ Промокод недействителен, уже использован или истек")

@dp.message(Command("listpromos"))
async def cmd_list_promos(message: Message) -> None:
    user_id = message.from_user.id
    username = message.from_user.username
    if not is_admin(user_id, username):
        await message.answer("❌ У вас нет прав для просмотра промокодов")
        return
    promos = await db.get_all_promos(include_used=False)
    if not promos:
        await message.answer("📋 Нет активных промокодов")
        return
    text = "📋 Активные промокоды:\n\n"
    for promo in promos:
        created_at = datetime.fromisoformat(promo['created_at']).strftime("%d.%m.%Y")
        expires_at = datetime.fromisoformat(promo['expires_at']).strftime("%d.%m.%Y") if promo['expires_at'] else "Бессрочно"
        remaining = promo['max_uses'] - promo['used_count']
        text += (
            f"🎫 Код: {promo['code']}\n"
            f"💰 Сумма: {format_number(promo['amount'])}\n"
            f"👥 Осталось активаций: {remaining}/{promo['max_uses']}\n"
            f"📅 Создан: {created_at}\n"
            f"⏰ Истекает: {expires_at}\n"
            f"{'─' * 20}\n"
        )
    await message.answer(text)

@dp.message(Command("promostats"))
async def cmd_promo_stats(message: Message, command: CommandObject) -> None:
    user_id = message.from_user.id
    username = message.from_user.username
    if not is_admin(user_id, username):
        await message.answer("❌ У вас нет прав для просмотра статистики")
        return
    if not command.args:
        await message.answer("❌ Пример: /promostats SUMMER2024")
        return
    args = command.args.split()
    if len(args) != 1:
        await message.answer("❌ Пример: /promostats SUMMER2024")
        return
    code = args[0].upper()
    stats = await db.get_promo_stats(code)
    if not stats:
        await message.answer(f"❌ Промокод {code} не найден")
        return
    created_at = datetime.fromisoformat(stats['created_at']).strftime("%d.%m.%Y %H:%M")
    expires_at = datetime.fromisoformat(stats['expires_at']).strftime("%d.%m.%Y") if stats['expires_at'] else "Бессрочно"
    remaining = stats['max_uses'] - stats['used_count']
    text = (
        f"📊 Статистика промокода {code}:\n\n"
        f"💰 Сумма: {format_number(stats['amount'])}\n"
        f"👥 Всего активаций: {stats['max_uses']}\n"
        f"✅ Использовано: {stats['used_count']}\n"
        f"📊 Осталось: {remaining}\n"
        f"📅 Создан: {created_at}\n"
        f"⏰ Истекает: {expires_at}\n"
    )
    if stats['users']:
        text += f"\n👤 Пользователи: {stats['users']}"
    await message.answer(text)


# ═══════════════════════════════════════════════════
# ПЛАТЁЖНАЯ СИСТЕМА
# ═══════════════════════════════════════════════════

@dp.message(Command("pay"))
async def cmd_pay(message: Message, state: FSMContext) -> None:
    if message.chat.type == "private":
        await message.answer("❌ Эта команда работает только в чате!")
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⭐ Звезды", callback_data="pay_stars")],
        [InlineKeyboardButton(text="💵 USDT", callback_data="pay_usdt")]
    ])
    await message.answer("💳 Выберите способ оплаты:", reply_markup=keyboard)
    await state.set_state(PaymentStates.choosing_method)

@dp.callback_query(PaymentStates.choosing_method, F.data.startswith("pay_"))
async def process_payment_method(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    payment_type = callback.data.replace("pay_", "")
    await state.update_data(payment_type=payment_type)
    if payment_type == "stars":
        await callback.message.edit_text(
            "💰 Напишите сумму пополнения в звездах (от 15 до 1000)\n"
            "Курс: 100 000 коинов за 15 звезд"
        )
    else:
        await callback.message.edit_text(
            "💰 Напишите сумму пополнения в USDT (от 0.15 до 1000)\n"
            "Курс: 100 000 коинов за 0.15 USDT"
        )
    await state.set_state(PaymentStates.entering_amount)

@dp.message(PaymentStates.entering_amount)
async def process_payment_amount(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    payment_type = data.get("payment_type")

    try:
        amount_text = message.text.replace(",", ".")
        if payment_type == "stars":
            amount = int(float(amount_text))
            if amount < 15 or amount > 1000:
                await message.answer("❌ Сумма должна быть от 15 до 1000 звезд")
                return
            coins = int((amount / 15) * 100000)
        else:
            amount = float(amount_text)
            if amount < 0.15 or amount > 1000:
                await message.answer("❌ Сумма должна быть от 0.15 до 1000 USDT")
                return
            coins = int((amount / 0.15) * 100000)

        admin_username = await db.get_next_admin(payment_type)

        if payment_type == "stars":
            instruction = f"отправляй подарок на сумму {amount} ⭐ @{admin_username}"
        else:
            instruction = f"отправляй чек на сумму {amount}$ @{admin_username}"

        payment_data = {
            'amount': amount, 'coins': coins, 'admin': admin_username,
            'user_id': message.from_user.id,
            'username': message.from_user.username,
            'first_name': message.from_user.first_name,
            'payment_type': payment_type
        }

        # Сохраняем запрос в БД
        payment_id = f"{message.from_user.id}_{int(datetime.now().timestamp())}"
        async with db.get_connection() as conn:
            await conn.execute(
                "INSERT INTO payment_requests (payment_id, user_id, coins, payment_type, admin_username, status) VALUES (?, ?, ?, ?, ?, ?)",
                (payment_id, message.from_user.id, coins, payment_type, admin_username, 'pending')
            )
            await conn.commit()

        # Сообщение пользователю с кнопкой подтверждения
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я отправил(а) оплату", callback_data=f"user_confirm_{payment_id}")]
        ])
        await message.answer(
            f"📤 {instruction}\n\n"
            f"После отправки нажмите кнопку ниже — админ получит уведомление.\n"
            f"💰 Вы получите: {format_number(coins)} коинов",
            reply_markup=keyboard
        )

        # Уведомляем админа
        await notify_admin(bot, admin_username, payment_data, payment_id)

    except ValueError:
        await message.answer("❌ Пожалуйста, введите корректную сумму")
        return

    await state.clear()

async def notify_admin(bot: Bot, admin_username: str, payment_data: dict, payment_id: str) -> None:
    try:
        admin_id = None
        for admin in ADMIN_IDS:
            try:
                chat = await bot.get_chat(admin)
                if chat.username and chat.username.lower() == admin_username.lower():
                    admin_id = admin
                    break
            except TelegramBadRequest:
                continue

        if admin_id:
            payment_type_text = "⭐ Звезды" if payment_data['payment_type'] == 'stars' else "💵 USDT"
            text = (
                f"💰 Новый запрос на пополнение!\n\n"
                f"👤 Пользователь: @{payment_data['username']} ({payment_data['first_name']})\n"
                f"💳 Способ: {payment_type_text}\n"
                f"💵 Сумма: {payment_data['amount']}\n"
                f"🎰 Коинов к выдаче: {format_number(payment_data['coins'])}\n\n"
                f"Нажмите кнопку для обработки платежа:"
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"pay_confirm_{payment_id}"),
                    InlineKeyboardButton(text="❌ Отменить", callback_data=f"pay_cancel_{payment_id}")
                ]
            ])
            await bot.send_message(chat_id=admin_id, text=text, reply_markup=keyboard)

    except TelegramBadRequest as e:
        logger.error(f"Ошибка уведомления администратора: {e}")
    except Exception as e:
        logger.error(f"Неожиданная ошибка: {e}")
        raise


@dp.callback_query(F.data.startswith("user_confirm_"))
async def user_confirm_payment(callback: CallbackQuery) -> None:
    """Пользователь нажал 'Я отправил оплату' — шлём уведомление всем админам"""
    await callback.answer()

    payment_id = callback.data.split("user_confirm_")[1]
    payment_request = await db.get_payment_request(payment_id)

    if not payment_request:
        await callback.message.edit_text("❌ Платёж не найден")
        return

    if payment_request['status'] != 'pending':
        await callback.message.edit_text("ℹ️ Этот платёж уже обработан")
        return

    user = await db.get_user(payment_request['user_id'])
    if user:
        username = f"@{user['username']}" if user['username'] else user['first_name']
    else:
        username = str(payment_request['user_id'])

    coins = payment_request['coins']

    # Находим ID нужного админа по username из платёжного запроса
    target_admin_username = payment_request['admin_username']
    admin_id = None

    # Ищем в базе данных по username
    async with db.get_connection() as conn:
        cursor = await conn.execute(
            "SELECT user_id FROM users WHERE username = ?", (target_admin_username,)
        )
        row = await cursor.fetchone()
        if row:
            admin_id = row[0]

    # Если не нашли в базе — используем ADMIN_IDS как запасной вариант
    if not admin_id:
        admin_id = ADMIN_IDS[0] if ADMIN_IDS else None
        logger.warning(f"Админ @{target_admin_username} не найден в базе, шлём первому из ADMIN_IDS")

    if admin_id:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=(
                    f"💸 Пользователь {username} подтвердил отправку денег\n\n"
                    f"💰 Сумма к зачислению: {format_number(coins)} коинов\n\n"
                    f"Чтобы зачислить напишите:\n"
                    f"/give {username} {coins}"
                )
            )
            logger.info(f"Уведомление отправлено админу @{target_admin_username} (ID: {admin_id})")
        except Exception as e:
            logger.error(f"Не удалось отправить сообщение админу {admin_id}: {e}")

    await callback.message.edit_text(
        f"{callback.message.text}\n\n"
        f"✅ Администратор уведомлён! Ожидайте зачисления."
    )


@dp.callback_query(F.data.startswith("pay_confirm_"))
async def payment_confirm(callback: CallbackQuery) -> None:
    """Админ нажал ✅ Подтвердить — коины начисляются, пользователь получает уведомление"""
    await callback.answer()

    payment_id = callback.data.split("pay_confirm_")[1]
    payment_request = await db.get_payment_request(payment_id)

    if not payment_request:
        await callback.message.edit_text(f"{callback.message.text}\n\n❌ Платёж не найден")
        return

    if payment_request['status'] != 'pending':
        await callback.answer("Этот платёж уже обработан", show_alert=True)
        return

    user_id = payment_request['user_id']
    coins = payment_request['coins']

    # Начисляем коины
    new_balance = await db.update_balance(user_id, coins)
    await db.update_payment_status(payment_id, 'completed')

    # Пишем пользователю
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"✅ Администратор подтвердил оплату!\n\n"
                f"🎰 Вам начислено {format_number(coins)} коинов\n"
                f"💳 Ваш новый баланс: {format_number(new_balance)}"
            )
        )
    except TelegramBadRequest as e:
        logger.error(f"Ошибка отправки сообщения пользователю: {e}")

    # Обновляем сообщение у админа
    await callback.message.edit_text(
        f"{callback.message.text}\n\n✅ Подтверждено! Начислено {format_number(coins)} коинов"
    )


@dp.callback_query(F.data.startswith("pay_cancel_"))
async def payment_cancel(callback: CallbackQuery) -> None:
    """Админ нажал ❌ Отменить — пользователь получает уведомление об отмене"""
    await callback.answer()

    payment_id = callback.data.split("pay_cancel_")[1]
    payment_request = await db.get_payment_request(payment_id)

    if not payment_request:
        await callback.message.edit_text(f"{callback.message.text}\n\n❌ Платёж не найден")
        return

    if payment_request['status'] != 'pending':
        await callback.answer("Этот платёж уже обработан", show_alert=True)
        return

    user_id = payment_request['user_id']
    await db.update_payment_status(payment_id, 'cancelled')

    # Пишем пользователю
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"❌ Администратор отменил пополнение.\n\n"
                f"Если вы считаете это ошибкой — обратитесь в поддержку."
            )
        )
    except TelegramBadRequest as e:
        logger.error(f"Ошибка отправки сообщения пользователю: {e}")

    # Обновляем сообщение у админа
    await callback.message.edit_text(
        f"{callback.message.text}\n\n❌ Платёж отменён"
    )


# ═══════════════════════════════════════════════════
# ОБРАБОТЧИКИ ИНТЕРАКТИВНЫХ ИГР
# ═══════════════════════════════════════════════════

def build_tower_keyboard(current_floor, tower, opened_cells):
    rows = []
    for floor in range(4, -1, -1):
        if floor > current_floor:
            row = [InlineKeyboardButton(text="🔒", callback_data="tower_locked") for _ in range(5)]
        elif floor == current_floor:
            row = [InlineKeyboardButton(text=str(i+1), callback_data=f"tower_choose_{floor}_{i}") for i in range(5)]
        else:
            row = []
            for i in range(5):
                cell_key = f"{floor}_{i}"
                sym = tower[floor][i] if cell_key in opened_cells else "⬜"
                row.append(InlineKeyboardButton(text=sym, callback_data="tower_locked"))
        rows.append(row)
    rows.append([InlineKeyboardButton(text="💰 Забрать выигрыш", callback_data="tower_cashout")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_tower_keyboard_final(tower, opened_cells):
    rows = []
    for floor in range(4, -1, -1):
        row = []
        for i in range(5):
            cell_key = f"{floor}_{i}"
            sym = tower[floor][i] if cell_key in opened_cells else "⬜"
            row.append(InlineKeyboardButton(text=sym, callback_data="tower_locked"))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(GameStates.tower_choosing, F.data == "tower_locked")
async def process_tower_locked(callback: CallbackQuery) -> None:
    await callback.answer()


@dp.callback_query(GameStates.tower_choosing, F.data == "tower_cashout")
async def process_tower_cashout(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if user_id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return
    bet = game_data['bet']
    current_floor = game_data['current_floor']
    tower = game_data['tower']
    opened_cells = game_data['opened_cells']
    # Множитель: этаж 1=1x, 2=2x, 3=3x, 4=4x, 5=5x
    if current_floor == 0:
        cashout_amount = bet  # ещё ничего не выбрано — возврат ставки
    else:
        cashout_amount = bet * current_floor
    new_balance = await db.update_balance(user_id, cashout_amount)
    await db.add_game_log(user_id, 'tower', bet, cashout_amount, f'cashout:{current_floor}')
    final_kb = build_tower_keyboard_final(tower, opened_cells)
    await callback.message.edit_text(
        f"💰 Вы забрали выигрыш!\n"
        f"Множитель: {current_floor}x\n"
        f"Получено: {format_number(cashout_amount)} коинов\n"
        f"💳 Баланс: {format_number(new_balance)}",
        reply_markup=final_kb
    )
    await state.clear()


@dp.callback_query(GameStates.tower_choosing, F.data.startswith("tower_choose_"))
async def process_tower_choice(callback: CallbackQuery, state: FSMContext) -> None:
    user_id = callback.from_user.id
    parts = callback.data.split("_")
    floor, cell_index = int(parts[2]), int(parts[3])

    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if user_id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return

    # Защита от спама — принимаем только первое нажатие на этаже
    if floor != game_data['current_floor']:
        await callback.answer()
        return
    if game_data.get('processing'):
        await callback.answer()
        return

    # Помечаем что обрабатываем — блокируем повторные нажатия
    game_data['processing'] = True
    await state.update_data(game_data=game_data)
    await callback.answer()

    bet = game_data['bet']
    tower = game_data['tower']
    wrong_positions = game_data['wrong_positions']
    current_floor = game_data['current_floor']
    opened_cells = game_data['opened_cells']

    cell_key = f"{floor}_{cell_index}"
    opened_cells.append(cell_key)

    if (floor, cell_index) in wrong_positions:
        tower[floor][cell_index] = '💥'
        new_balance = await db.update_balance(user_id, -bet)
        await db.add_game_log(user_id, 'tower', bet, 0, f'lose:{floor}_{cell_index}')
        for wr_floor, wr_cell in wrong_positions:
            key = f"{wr_floor}_{wr_cell}"
            if key not in opened_cells:
                opened_cells.append(key)
            tower[wr_floor][wr_cell] = '💥'
        final_kb = build_tower_keyboard_final(tower, opened_cells)
        await callback.message.edit_text(
            f"💥 Ловушка на {floor + 1} этаже!\n"
            f"💸 Потеряно: {format_number(bet)}\n"
            f"💳 Баланс: {format_number(new_balance)}",
            reply_markup=final_kb
        )
        await state.clear()
    else:
        tower[floor][cell_index] = '✅'
        current_floor += 1

        if current_floor >= 5:
            winnings = bet * 5  # 5x за прохождение всех этажей
            new_balance = await db.update_balance(user_id, winnings)
            await db.add_game_log(user_id, 'tower', bet, winnings, 'win')
            for f in range(5):
                for c in range(5):
                    key = f"{f}_{c}"
                    if key not in opened_cells:
                        opened_cells.append(key)
                    if (f, c) not in wrong_positions:
                        tower[f][c] = '✅'
            final_kb = build_tower_keyboard_final(tower, opened_cells)
            await callback.message.edit_text(
                f"🎉 Победа! Все 5 этажей пройдены!\n"
                f"💰 Получено: {format_number(winnings)}\n"
                f"💳 Баланс: {format_number(new_balance)}",
                reply_markup=final_kb
            )
            await state.clear()
        else:
            game_data['tower'] = tower
            game_data['current_floor'] = current_floor
            game_data['opened_cells'] = opened_cells
            game_data['processing'] = False
            await state.update_data(game_data=game_data)
            keyboard = build_tower_keyboard(current_floor, tower, opened_cells)
            await callback.message.edit_text(
                f"🏰 Башня — этаж {current_floor + 1} из 5\n"
                f"💰 Текущий множитель: {current_floor}x\n"
                f"Выберите одну из 5 кнопок:",
                reply_markup=keyboard
            )



@dp.callback_query(GameStates.gold_choosing, F.data == "gold_cashout")
async def process_gold_cashout(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if callback.from_user.id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return
    bet = game_data['bet']
    new_balance = await db.update_balance(user_id, bet)
    await db.add_game_log(user_id, 'gold', bet, bet, 'cashout')
    await callback.message.edit_text(
        f"💰 Вы забрали свою ставку!\n💳 Ваш баланс: {format_number(new_balance)}"
    )
    await state.clear()

@dp.callback_query(GameStates.gold_choosing, F.data.startswith("gold_choose_"))
async def process_gold_choice(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    chosen_row = int(callback.data.split("_")[2])
    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if callback.from_user.id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return
    bet = game_data['bet']
    correct_row = game_data['correct_row']
    rows = game_data['rows']
    win = (chosen_row == correct_row) and get_win_chance()
    display = '\n'.join([''.join(row) for row in rows])
    if win:
        winnings = bet * 2
        new_balance = await db.update_balance(user_id, winnings)
        await db.add_game_log(user_id, 'gold', bet, winnings, f'win:{correct_row}')
        await callback.message.edit_text(
            f"Поле:\n{display}\n🎉 Выигрыш! Правильный ряд {chosen_row + 1}!\n"
            f"💰 Получено: {format_number(winnings)}\n💳 Баланс: {format_number(new_balance)}"
        )
    else:
        new_balance = await db.update_balance(user_id, -bet)
        await db.add_game_log(user_id, 'gold', bet, 0, f'lose:{correct_row}')
        await callback.message.edit_text(
            f"Поле:\n{display}\n😢 Проигрыш! Правильный ряд {correct_row + 1}\n"
            f"💸 Потеряно: {format_number(bet)}\n💳 Баланс: {format_number(new_balance)}"
        )
    await state.clear()

@dp.callback_query(GameStates.mines_playing, F.data == "mines_cashout")
async def process_mines_cashout(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if callback.from_user.id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return
    bet = game_data['bet']
    opened_cells = game_data['opened_cells']
    mine_positions = game_data['mine_positions']
    safe_opened = len([cell for cell in opened_cells if cell not in mine_positions])
    cashout_amount = int(bet * (1 + safe_opened / 10))
    new_balance = await db.update_balance(user_id, cashout_amount)
    await db.add_game_log(user_id, 'mines', bet, cashout_amount, f'cashout:{safe_opened}')
    await callback.message.edit_text(
        f"💰 Вы забрали свой выигрыш!\n"
        f"Открыто безопасных клеток: {safe_opened}\n"
        f"💳 Ваш баланс: {format_number(new_balance)}"
    )
    await state.clear()

@dp.callback_query(GameStates.mines_playing, F.data.startswith("mines_open_"))
async def process_mines_open(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    cell_index = int(callback.data.split("_")[2])
    game_data = (await state.get_data()).get('game_data')
    if not game_data:
        await callback.answer("❌ Игра не найдена", show_alert=True)
        await state.clear()
        return
    if callback.from_user.id != game_data['user_id']:
        await callback.answer("❌ Это не ваша игра!", show_alert=True)
        return

    bet = game_data['bet']
    mines_count = game_data['mines_count']
    mine_positions = game_data['mine_positions']
    field = game_data['field']
    opened_cells = game_data['opened_cells']

    if cell_index in opened_cells:
        await callback.answer("❌ Эта клетка уже открыта", show_alert=True)
        return
    opened_cells.append(cell_index)

    if cell_index in mine_positions:
        field[cell_index] = '💥'
        new_balance = await db.update_balance(user_id, -bet)
        await db.add_game_log(user_id, 'mines', bet, 0, f'lose:{cell_index}')
        for mine_pos in mine_positions:
            field[mine_pos] = '💥'
        field_display = '\n'.join([''.join(field[i:i+5]) for i in range(0, 25, 5)])
        await callback.message.edit_text(
            f"💥 Мина!\nПоле:\n{field_display}\n"
            f"💸 Потеряно: {format_number(bet)}\n💳 Баланс: {format_number(new_balance)}"
        )
        await state.clear()
    else:
        field[cell_index] = '✅'
        safe_positions = [i for i in range(25) if i not in mine_positions]
        win = len([cell for cell in opened_cells if cell in safe_positions]) >= len(safe_positions) - 1

        if win:
            winnings = int(bet * (1 + mines_count / 25))
            new_balance = await db.update_balance(user_id, winnings)
            await db.add_game_log(user_id, 'mines', bet, winnings, f'win:{cell_index}')
            for safe_pos in safe_positions:
                if safe_pos not in opened_cells:
                    field[safe_pos] = '✅'
            field_display = '\n'.join([''.join(field[i:i+5]) for i in range(0, 25, 5)])
            await callback.message.edit_text(
                f"🎉 Победа!\nПоле:\n{field_display}\n"
                f"💰 Получено: {format_number(winnings)}\n💳 Баланс: {format_number(new_balance)}"
            )
            await state.clear()
        else:
            game_data['field'] = field
            game_data['opened_cells'] = opened_cells
            await state.update_data(game_data=game_data)

            keyboard_with_cashout = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text=f"{i+1}", callback_data=f"mines_open_{i}")
                    if i not in opened_cells else
                    InlineKeyboardButton(text="🔒", callback_data=f"mines_locked_{i}")
                    for i in range(row*5, row*5+5)
                ]
                for row in range(5)
            ] + [
                [InlineKeyboardButton(text="💰 Забрать выигрыш", callback_data="mines_cashout")]
            ])
            field_display = '\n'.join([''.join(field[i:i+5]) for i in range(0, 25, 5)])
            await callback.message.edit_text(
                f"💣 Игра в Мины!\n\n"
                f"Мин: {mines_count} | Открыто: {len([c for c in opened_cells if c not in mine_positions])}\n"
                f"Поле:\n{field_display}\n\nВыберите клетку или заберите выигрыш:",
                reply_markup=keyboard_with_cashout
            )

# Список всех зарегистрированных команд
KNOWN_COMMANDS = {
    "start", "balance", "profile", "transfer", "help",
    "ruletka", "mines", "cube", "gold", "tower",
    "log", "topbalance", "bonus", "promo", "createpromo",
    "listpromos", "promostats", "pay", "give"
}

# Обработка неизвестных команд (должна быть последней)
@dp.message()
async def unknown_command(message: Message) -> None:
    if not message.text or not message.text.startswith('/'):
        return
    # Извлекаем имя команды без / и без аргументов
    cmd = message.text.split()[0].lstrip('/').split('@')[0].lower()
    if cmd in KNOWN_COMMANDS:
        return  # Зарегистрированная команда — не трогаем
    await message.answer("❌ Неизвестная команда")

# Запуск бота
async def main() -> None:
    await db.init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    print("Бот запущен...")
    # Собираем ID всех админов из базы по username
    admin_ids_set = set(ADMIN_IDS)
    async with db.get_connection() as conn:
        for uname in ADMIN_USERNAMES:
            cursor = await conn.execute("SELECT user_id FROM users WHERE username = ?", (uname,))
            row = await cursor.fetchone()
            if row:
                admin_ids_set.add(row[0])
                print(f"Найден админ @{uname} с ID {row[0]}")
            else:
                print(f"Админ @{uname} не найден в базе (ещё не писал боту)")
    # Тест при старте
    for admin_id in admin_ids_set:
        try:
            await bot.send_message(chat_id=admin_id, text="✅ Бот запущен и готов к работе!")
            print(f"Тест: сообщение админу {admin_id} отправлено успешно")
        except Exception as e:
            print(f"ОШИБКА: не удалось отправить сообщение админу {admin_id}: {e}")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())