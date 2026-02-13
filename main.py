import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageEntity
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

BASE = Path(__file__).resolve().parent
VALENTINES_PATH = BASE / "valentines.json"
USERS_PATH = BASE / "users.json"

TEXTS = {
    "start": "Привет! 💌 Кому хочешь отправить валентинку? Напиши @username.",
    "username_invalid": "Напиши, пожалуйста, username в формате @exampleusername",
    "anonymous_choice": "Отправить анонимно или указать от кого?",
    "message_ok": "Супер! Теперь отправь любое сообщение — текст, фото, голосовое или видео. Всё сойдёт.",
    "message_invalid": "Отправь текст, фото, аудио, видео или голосовое — тогда смогу отправить это как валентинку.",
    "preview": "Вот так это увидит получатель 👇",
    "saved": "Готово! 💝 Сообщение отправим 15 февраля.",
    "save_error": "Что-то пошло не так. Начни заново с /start",
    "sender_notice": "Тебе пришла валентинка от @{}",
}

# content_type -> (bot method, kwarg for file_id)
SEND_METHODS = {
    "text": ("send_message", "text"),
    "photo": ("send_photo", "photo"),
    "audio": ("send_audio", "audio"),
    "document": ("send_document", "document"),
    "video": ("send_video", "video"),
    "voice": ("send_voice", "voice"),
    "video_note": ("send_video_note", "video_note"),
}

router = Router()


class States(StatesGroup):
    wait_username = State()
    wait_anonymous = State()
    wait_message = State()


def load_json(path: Path, default: list | dict) -> list | dict:
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: list | dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_valentines() -> list[dict]:
    return load_json(VALENTINES_PATH, [])


def load_users() -> dict[str, int]:
    return load_json(USERS_PATH, {})


def save_valentine(record: dict) -> None:
    data = load_valentines()
    data.append(record)
    save_json(VALENTINES_PATH, data)


def save_user(username: str | None, user_id: int) -> None:
    if not username:
        return
    users = load_users()
    users[username.lower().strip()] = user_id
    save_json(USERS_PATH, users)


def _entities_to_dicts(entities: list[MessageEntity] | None) -> list[dict]:
    if not entities:
        return []
    out = []
    for e in entities:
        d = {"type": e.type, "offset": e.offset, "length": e.length}
        if getattr(e, "url", None):
            d["url"] = e.url
        if getattr(e, "language", None):
            d["language"] = e.language
        if getattr(e, "custom_emoji_id", None) is not None:
            d["custom_emoji_id"] = e.custom_emoji_id
        out.append(d)
    return out


def _dicts_to_entities(dicts: list[dict]) -> list[MessageEntity]:
    out = []
    for d in dicts or []:
        if d.get("type") == "custom_emoji" and "custom_emoji_id" not in d:
            continue
        out.append(MessageEntity(**d))
    return out


def extract_payload(msg: Message) -> dict | None:
    ct = msg.content_type
    payload: dict = {"type": ct, "text": msg.text or msg.caption or ""}
    if ct == "text":
        if msg.entities:
            payload["entities"] = _entities_to_dicts(msg.entities)
        return payload
    if ct not in SEND_METHODS:
        return None
    attr = "photo" if ct == "photo" else ct
    obj = getattr(msg, attr, None)
    if obj is None:
        return None
    file_id = obj[-1].file_id if ct == "photo" else obj.file_id
    payload["file_id"] = file_id
    if msg.caption:
        payload["caption"] = msg.caption
    if getattr(msg, "caption_entities", None):
        payload["caption_entities"] = _entities_to_dicts(msg.caption_entities)
    return payload


async def send_payload(bot: Bot, chat_id: int, payload: dict) -> bool:
    t = payload.get("type", "text")
    if t not in SEND_METHODS:
        return False
    method_name, file_kw = SEND_METHODS[t]
    text = payload.get("text") or payload.get("caption") or ""
    kwargs = {"chat_id": chat_id}
    if t == "text":
        kwargs["text"] = text
        if payload.get("entities"):
            kwargs["entities"] = _dicts_to_entities(payload["entities"])
    else:
        kwargs[file_kw] = payload.get("file_id")
        if t != "video_note" and text:
            kwargs["caption"] = text
            if payload.get("caption_entities"):
                kwargs["caption_entities"] = _dicts_to_entities(payload["caption_entities"])
    try:
        await getattr(bot, method_name)(**kwargs)
        return True
    except Exception as e:
        log.exception("send_payload failed chat_id=%s type=%s: %s", chat_id, t, e)
        return False


async def send_all_valentines(bot: Bot) -> tuple[int, int, int]:
    """Отправляет неотправленные валентинки. Возвращает (sent, skipped, errors). skipped = получатель не в боте (валентинка сохранена)."""
    valentines = load_valentines()
    users = load_users()
    pending = [r for r in valentines if not r.get("sent_at")]
    log.info("send_all_valentines: всего %d, к отправке %d", len(valentines), len(pending))
    sent = skipped = errors = 0
    now = datetime.now(timezone.utc).isoformat()
    for r in pending:
        target = (r.get("target_username") or "").lower()
        target_id = users.get(target)
        if not target_id:
            log.warning("пропуск: @%s не в боте", target or "?")
            skipped += 1
            continue
        anonymous = r.get("anonymous", True)
        sender_username = r.get("sender_username")
        try:
            if not anonymous and sender_username:
                await bot.send_message(chat_id=target_id, text=TEXTS["sender_notice"].format(sender_username))
            if await send_payload(bot, target_id, r.get("payload") or {}):
                r["sent_at"] = now
                sent += 1
            else:
                errors += 1
        except Exception as e:
            log.exception("send failed target_id=%s: %s", target_id, e)
            errors += 1
    if sent:
        save_json(VALENTINES_PATH, valentines)
    log.info("send_all_valentines: отправлено=%d пропущено=%d ошибок=%d", sent, skipped, errors)
    return sent, skipped, errors


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    user = message.from_user
    save_user(user.username, user.id)
    log.info("/start user_id=%s username=%s", user.id, user.username)
    await state.clear()
    await state.set_state(States.wait_username)
    await message.answer(TEXTS["start"])


@router.message(States.wait_username, F.text)
async def on_username(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip().lstrip("@").split()
    if not raw:
        await message.answer(TEXTS["username_invalid"])
        return
    target = raw[0]
    log.info("target_username=%s from user_id=%s", target, message.from_user.id)
    await state.update_data(target_username=target)
    await state.set_state(States.wait_anonymous)
    btn_anon = InlineKeyboardButton(text="Анонимно", callback_data="anon:1")
    btn_named = InlineKeyboardButton(text="Не анонимно", callback_data="anon:0")
    kb = InlineKeyboardMarkup(inline_keyboard=[[btn_anon, btn_named]])
    await message.answer(TEXTS["anonymous_choice"], reply_markup=kb)


@router.callback_query(F.data.startswith("anon:"))
async def on_anonymous_choice(cq: CallbackQuery, state: FSMContext) -> None:
    anonymous = cq.data.split(":")[1] == "1"
    await state.update_data(anonymous=anonymous)
    await state.set_state(States.wait_message)
    log.info("anonymous=%s user_id=%s", anonymous, cq.from_user.id)
    await cq.message.edit_text(TEXTS["message_ok"])
    await cq.answer()


@router.message(States.wait_message)
async def on_message_content(message: Message, state: FSMContext, bot: Bot) -> None:
    payload = extract_payload(message)
    if not payload:
        await message.answer(TEXTS["message_invalid"])
        return
    log.info("preview payload type=%s user_id=%s", payload.get("type"), message.from_user.id)
    await state.update_data(payload=payload)
    await message.copy_to(chat_id=message.chat.id)
    btn = InlineKeyboardButton(text="Сохранить", callback_data="save")
    await message.answer(TEXTS["preview"], reply_markup=InlineKeyboardMarkup(inline_keyboard=[[btn]]))


@router.callback_query(F.data == "save")
async def on_save(cq: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    target, payload, anonymous = data.get("target_username"), data.get("payload"), data.get("anonymous", True)
    if not target or not payload:
        log.warning("on_save: нет target или payload user_id=%s", cq.from_user.id)
        await cq.answer(TEXTS["save_error"], show_alert=True)
        return
    save_valentine({
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sender_user_id": cq.from_user.id,
        "sender_username": cq.from_user.username,
        "target_username": target,
        "anonymous": anonymous,
        "payload": payload,
    })
    log.info("valentine saved: %s -> @%s", cq.from_user.id, target)
    await state.clear()
    await cq.message.edit_text(TEXTS["saved"])
    await cq.answer()


async def main() -> None:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN не задан. Добавь в .env или окружение.")
    bot = Bot(token=token)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    log.info("polling started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "send":
        token = os.environ.get("BOT_TOKEN")
        if not token:
            raise SystemExit("BOT_TOKEN не задан.")
        async def run():
            bot = Bot(token=token)
            sent, skipped, err = await send_all_valentines(bot)
            await bot.session.close()
            log.info("Отправлено: %d, пропущено (нет в боте): %d, ошибок: %d", sent, skipped, err)
        asyncio.run(run())
    else:
        asyncio.run(main())
