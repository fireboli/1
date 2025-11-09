from __future__ import annotations

import asyncio
import logging
import random
import traceback as tb
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Callable, TypeVar

from telegram import ChatPermissions, Dice, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, DiceEmoji, ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackContext, CallbackQueryHandler,
                          ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .config import BotSettings
from .database import ModerationDatabase
from .economy_db import EconomyDatabase

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable)

# Уровни администраторов
ADMIN_LEVEL_USER = 0  # Обычный пользователь
ADMIN_LEVEL_MODERATOR = 1  # Модератор (может мутить)
ADMIN_LEVEL_SENIOR_MODERATOR = 2  # Старший модератор (может банить, мутить)
ADMIN_LEVEL_ADMIN = 3  # Администратор (все права модерации)
ADMIN_LEVEL_SUPERUSER = 4  # Суперпользователь (нельзя понизить, может управлять уровнями)

LEVEL_NAMES = {
    ADMIN_LEVEL_USER: "👤 Пользователь",
    ADMIN_LEVEL_MODERATOR: "🛡️ Модератор",
    ADMIN_LEVEL_SENIOR_MODERATOR: "⭐ Старший модератор",
    ADMIN_LEVEL_ADMIN: "👑 Администратор",
    ADMIN_LEVEL_SUPERUSER: "🌟 Суперпользователь",
}


async def handle_error(
    error: Exception,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command_name: str | None = None,
) -> str:
    """
    Обрабатывает ошибку: сохраняет в базу данных и возвращает текст для цитаты.
    """
    error_type = type(error).__name__
    error_message = str(error)
    traceback_text = "".join(tb.format_exception(type(error), error, error.__traceback__))

    user_id = update.effective_user.id if update.effective_user else None
    chat_id = update.effective_chat.id if update.effective_chat else None

    try:
        db: ModerationDatabase = context.application.bot_data.get("db")
        if db:
            error_id = await db.log_error(
                error_type=error_type,
                error_message=error_message,
                command=command_name,
                user_id=user_id,
                chat_id=chat_id,
                traceback=traceback_text,
            )
        else:
            error_id = None
    except Exception as e:
        logger.error(f"Failed to log error to database: {e}")
        error_id = None

    logger.error(f"Error in command {command_name}: {error_type}: {error_message}", exc_info=error)

    # Формируем текст для цитаты
    # Обрезаем сообщение об ошибке до 2000 символов, чтобы избежать "Message is too long"
    max_error_length = 2000
    truncated_message = error_message[:max_error_length] if len(error_message) > max_error_length else error_message
    if len(error_message) > max_error_length:
        truncated_message += "..."
    
    error_text = f"⚠️ <b>Ошибка # {error_id if error_id else '?'}</b>\n"
    error_text += f"🔴 <code>{error_type}</code>\n"
    error_text += f"📝 {truncated_message}"

    return error_text


def error_handler(command_name: str | None = None):
    """
    Декоратор для обработки ошибок в командах.
    Сохраняет ошибку в базу и добавляет её в конец сообщения как цитату.
    """

    def decorator(func: F) -> F:
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            try:
                await func(update, context)
            except Exception as e:
                cmd_name = command_name or func.__name__.replace("cmd_", "")
                error_quote = await handle_error(e, update, context, cmd_name)

                # Пытаемся отправить сообщение с ошибкой
                try:
                    message = update.effective_message
                    if message:
                        error_msg = await message.reply_html(
                            f"❌ <b>Произошла ошибка при выполнении команды</b>\n\n"
                            f"Попробуйте позже или обратитесь к администратору.\n\n"
                            f"<blockquote>{error_quote}</blockquote>",
                            quote=True,
                        )
                        
                        # Удаляем сообщение об ошибке через 30 секунд
                        async def delete_error_message():
                            try:
                                await asyncio.sleep(30)
                                await error_msg.delete()
                            except Exception as delete_error:
                                logger.debug(f"Failed to delete error message: {delete_error}")
                        
                        # Запускаем задачу удаления в фоне
                        # Используем context.application для создания задачи, если доступно
                        if hasattr(context.application, 'create_task'):
                            context.application.create_task(delete_error_message())
                        else:
                            asyncio.create_task(delete_error_message())
                except BadRequest as bad_request:
                    # Игнорируем ошибку "Message is too long" - не показываем её пользователю
                    if "Message is too long" in str(bad_request):
                        logger.debug(f"Error message too long, skipping display: {bad_request}")
                    else:
                        logger.error(f"Failed to send error message: {bad_request}")
                except Exception as send_error:
                    logger.error(f"Failed to send error message: {send_error}")

        return wrapper  # type: ignore

    return decorator


async def get_user_level(user_id: int, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Получает уровень пользователя (с учётом суперпользователей и Telegram админов)."""
    # Суперпользователи всегда имеют максимальный уровень
    if user_id in getattr(context.application, "superusers", set()):
        return ADMIN_LEVEL_SUPERUSER

    # Проверяем уровень в базе данных
    db: ModerationDatabase = context.application.bot_data["db"]
    level = await db.get_admin_level(user_id, chat_id)

    # Если уровень не установлен, проверяем Telegram админов
    if level == 0:
        try:
            member = await context.bot.get_chat_member(chat_id, user_id)
            if member.status == ChatMemberStatus.OWNER:
                return ADMIN_LEVEL_ADMIN
            elif member.status == ChatMemberStatus.ADMINISTRATOR:
                return ADMIN_LEVEL_SENIOR_MODERATOR
        except Exception:
            pass

    return level


async def get_user_id_from_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, arg_index: int = 0
) -> int | None:
    """
    Получает user_id из различных источников:
    1. Ответ на сообщение (reply_to_message)
    2. @username из аргументов
    3. user_id из аргументов
    
    Возвращает user_id или None если не удалось определить.
    """
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return None
    
    # Приоритет 1: Ответ на сообщение
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    
    # Приоритет 2: Аргументы команды
    if context.args and len(context.args) > arg_index:
        arg = context.args[arg_index].strip()
        
        # Если это @username
        if arg.startswith("@"):
            username = arg[1:]  # Убираем @
            try:
                # Пытаемся найти пользователя в чате
                member = await context.bot.get_chat_member(chat.id, f"@{username}")
                return member.user.id
            except Exception:
                # Если не нашли в чате, пытаемся через get_chat
                try:
                    chat_info = await context.bot.get_chat(f"@{username}")
                    return chat_info.id
                except Exception:
                    return None
        
        # Если это число (user_id)
        try:
            return int(arg)
        except ValueError:
            return None
    
    return None


async def ensure_privileged(update: Update, context: ContextTypes.DEFAULT_TYPE, min_level: int = ADMIN_LEVEL_MODERATOR) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return False

    user_level = await get_user_level(user.id, chat.id, context)

    if user_level >= min_level:
        return True

    level_name = LEVEL_NAMES.get(min_level, f"Уровень {min_level}")
    await update.effective_message.reply_html(
        f"⚠️ <b>Доступ запрещён</b>\n\n"
        f"🔒 У вас недостаточно прав для использования этой команды.\n\n"
        f"📊 Ваш уровень: {LEVEL_NAMES.get(user_level, f'Уровень {user_level}')}\n"
        f"📈 Требуется: {level_name}\n\n"
        f"💡 Обратитесь к администратору для повышения уровня."
    )
    return False


async def send_private_notification(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    message_text: str,
    chat_name: str | None = None,
) -> bool:
    """
    Отправляет уведомление пользователю в личные сообщения.
    
    Args:
        context: Контекст бота
        user_id: ID пользователя
        message_text: Текст уведомления
        chat_name: Название чата (опционально)
    
    Returns:
        True если сообщение отправлено успешно, False в противном случае
    """
    try:
        # Формируем полное сообщение
        full_message = message_text
        if chat_name:
            full_message = f"📢 <b>Уведомление из чата: {chat_name}</b>\n\n{message_text}"
        
        # Отправляем сообщение в личку
        await context.bot.send_message(
            chat_id=user_id,
            text=full_message,
            parse_mode=ParseMode.HTML,
        )
        return True
    except BadRequest as e:
        # Пользователь заблокировал бота или не может получить сообщения
        error_msg = str(e).lower()
        if "blocked" in error_msg or "chat not found" in error_msg or "bot was blocked" in error_msg:
            logger.debug(f"Не удалось отправить уведомление пользователю {user_id}: пользователь заблокировал бота")
        else:
            logger.warning(f"Ошибка при отправке уведомления пользователю {user_id}: {e}")
        return False
    except Exception as e:
        logger.warning(f"Неожиданная ошибка при отправке уведомления пользователю {user_id}: {e}")
        return False


def _build_mute_permissions() -> ChatPermissions:
    return ChatPermissions(can_send_messages=False)


def _build_default_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True,
        can_send_media_messages=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_change_info=False,
        can_invite_users=True,
        can_pin_messages=False,
    )


@error_handler("start")
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_html(
        "👋 <b>Привет!</b>\n\n"
        "🛡️ Я <b>Страж Чата</b> — ваш надёжный помощник в модерации!\n\n"
        "✨ <b>Мои возможности:</b>\n"
        "🚫 Бан нарушителей\n"
        "🔇 Временный и бессрочный мут\n"
        "📋 Управление чёрным списком\n"
        "📊 Журнал всех действий\n"
        "🔄 Автоматический бан при возвращении\n\n"
        "💬 Используйте /help для списка команд"
    )


@error_handler("ban")
async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_SENIOR_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для бана.\n\n"
            "💡 Примеры:\n"
            "• <code>/ban @username [причина]</code>\n"
            "• Ответьте на сообщение и напишите <code>/ban [причина]</code>"
        )
        return

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    # Причина: если был ответ, все аргументы - причина
    # Если был @username, причина начинается со второго аргумента
    if message.reply_to_message:
        reason = " ".join(context.args) if context.args else "Причина не указана"
    else:
        reason = " ".join(context.args[1:]) if len(context.args) > 1 else "Причина не указана"

    await context.bot.ban_chat_member(chat.id, target_id)
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.add_to_blacklist(target_id, reason)
    await db.log_action("ban", target_id, update.effective_user.id, reason)

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    await message.reply_html(
        f"🚫 <b>Пользователь забанен</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📝 Причина: <i>{reason}</i>\n\n"
        f"☠️ Добавлен в чёрный список"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"🚫 <b>Вы были забанены</b>\n\n"
        f"📝 Причина: <i>{reason}</i>\n\n"
        f"☠️ Вы добавлены в чёрный список и не сможете вернуться в чат.",
        chat_title,
    )


@error_handler("unban")
async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_SENIOR_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    user_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not user_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для разбанивания.\n\n"
            "💡 Примеры:\n"
            "• <code>/unban @username</code>\n"
            "• Ответьте на сообщение пользователя и напишите <code>/unban</code>"
        )
        return

    try:
        target_user = await context.bot.get_chat_member(chat.id, user_id)
        user_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        user_name = f"ID {user_id}"
        username = None

    await context.bot.unban_chat_member(chat.id, user_id, only_if_banned=True)
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_from_blacklist(user_id)
    await db.log_action("unban", user_id, update.effective_user.id)

    username_text = f"@{username}" if username else f"<code>{user_id}</code>"
    await message.reply_html(
        f"✅ <b>Пользователь разбанен</b>\n\n"
        f"👤 <b>{user_name}</b>\n"
        f"🆔 {username_text}\n"
        f"♻️ Удалён из чёрного списка"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        user_id,
        f"✅ <b>Вы были разбанены</b>\n\n"
        f"♻️ Вы удалены из чёрного списка и можете вернуться в чат.",
        chat_title,
    )


@error_handler("mute")
async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            "• <code>/mute @username 60</code> — мут на 1 час\n"
            "• <code>/mute @username 0</code> — бессрочный мут\n"
            "• Ответьте на сообщение и напишите <code>/mute 60</code>"
        )
        return

    # Определяем индекс аргумента с длительностью
    # Если был ответ на сообщение, длительность - первый аргумент (индекс 0)
    # Если был @username, длительность - второй аргумент (индекс 1)
    duration_arg_index = 0 if message.reply_to_message else 1

    if len(context.args) <= duration_arg_index:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "⏱️ Укажите длительность мута в минутах.\n\n"
            "💡 Примеры:\n"
            "• <code>/mute @username 60</code> — мут на 1 час\n"
            "• <code>/mute @username 0</code> — бессрочный мут\n"
            "• Ответьте на сообщение и напишите <code>/mute 60</code>"
        )
        return

    try:
        minutes = int(context.args[duration_arg_index])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Длительность должна быть числом минут."
        )
        return

    # Причина начинается со следующего аргумента после длительности
    reason_start_index = duration_arg_index + 1
    reason = " ".join(context.args[reason_start_index:]) if len(context.args) > reason_start_index else "Причина не указана"

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    until_date = None
    if minutes > 0:
        until_dt = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        until_date = until_dt

    await context.bot.restrict_chat_member(
        chat.id,
        target_id,
        permissions=_build_mute_permissions(),
        until_date=until_date,
    )

    db: ModerationDatabase = context.application.bot_data["db"]
    timestamp = int(until_date.timestamp()) if until_date else None
    await db.add_mute(target_id, chat.id, timestamp)
    await db.log_action("mute", target_id, update.effective_user.id, f"{minutes}m | {reason}")

    if timestamp:
        context.job_queue.run_once(
            callback=unmute_job,
            when=until_date,
            name=f"unmute:{chat.id}:{target_id}",
            data={"chat_id": chat.id, "user_id": target_id},
        )

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    duration_text = f"{minutes} мин." if minutes > 0 else "бессрочно"
    await message.reply_html(
        f"🔇 <b>Пользователь замьючен</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"⏱️ Длительность: <b>{duration_text}</b>\n"
        f"📝 Причина: <i>{reason}</i>"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    if minutes > 0:
        hours = minutes // 60
        mins = minutes % 60
        time_text = f"{hours} ч. {mins} мин." if hours > 0 else f"{minutes} мин."
        notification_text = (
            f"🔇 <b>Вы были замьючены</b>\n\n"
            f"⏱️ Длительность: <b>{time_text}</b>\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"⏰ Мут будет автоматически снят через {time_text}."
        )
    else:
        notification_text = (
            f"🔇 <b>Вы были замьючены</b>\n\n"
            f"⏱️ Длительность: <b>бессрочно</b>\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"💡 Обратитесь к администратору для снятия мута."
        )
    await send_private_notification(context, target_id, notification_text, chat_title)


@error_handler("unmute")
async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для снятия мута.\n\n"
            "💡 Примеры:\n"
            "• <code>/unmute @username</code>\n"
            "• Ответьте на сообщение и напишите <code>/unmute</code>"
        )
        return

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    await _lift_restrictions(context, chat.id, target_id)

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_mute(target_id, chat.id)
    await db.log_action("unmute", target_id, update.effective_user.id)

    job_name = f"unmute:{chat.id}:{target_id}"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    await message.reply_html(
        f"🔊 <b>Мут снят</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"✅ Пользователь снова может писать"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"🔊 <b>Мут снят</b>\n\n"
        f"✅ Вы снова можете писать в чате.",
        chat_title,
    )


@error_handler("blacklist")
async def cmd_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return

    message = update.effective_message
    db: ModerationDatabase = context.application.bot_data["db"]

    if not context.args:
        entries = await db.get_audit_log(limit=10)
        if not entries:
            await message.reply_html(
                "📊 <b>Журнал действий</b>\n\n"
                "📭 Журнал пуст. Ещё не было выполнено действий модерации."
            )
            return
        
        formatted = "\n".join(
            f"• <code>{row['created_at']}</code> | <b>{row['action']}</b> → <code>{row['target_user_id']}</code>"
            + (f" ({row.get('metadata', '')})" if row.get('metadata') else "")
            for row in entries
        )
        await message.reply_html(
            "📊 <b>Журнал действий</b>\n\n"
            "📋 <i>Последние 10 записей:</i>\n\n" + formatted
        )
        return

    action = context.args[0].lower()

    if action not in {"add", "remove", "list"}:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование:\n"
            "• <code>/blacklist list</code> — показать список\n"
            "• <code>/blacklist add @username [причина]</code>\n"
            "• <code>/blacklist remove @username</code>\n\n"
            "💡 Также можно ответить на сообщение пользователя"
        )
        return

    if action == "list":
        rows = await db.list_blacklist()

        if not rows:
            await message.reply_html(
                "☠️ <b>Чёрный список</b>\n\n"
                "📭 Список пуст. Все пользователи могут входить в чат."
            )
            return

        lines = []
        for user_id, reason in rows:
            try:
                # Пытаемся получить информацию о пользователе
                target_user = await context.bot.get_chat_member(message.chat.id, user_id)
                username = target_user.user.username
                user_display = f"@{username}" if username else target_user.user.full_name
            except Exception:
                user_display = f"ID {user_id}"
            lines.append(f"• {user_display} (<code>{user_id}</code>) — <i>{reason}</i>")
        
        await message.reply_html(
            "☠️ <b>Чёрный список</b>\n\n"
            f"👥 Всего пользователей: <b>{len(rows)}</b>\n\n" + "\n".join(lines)
        )
        return

    # Для add и remove нужен пользователь
    target_id = await get_user_id_from_input(update, context, arg_index=1)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            f"• <code>/blacklist {action} @username</code>\n"
            f"• Ответьте на сообщение и напишите <code>/blacklist {action}</code>"
        )
        return

    try:
        target_user = await context.bot.get_chat_member(message.chat.id, target_id)
        user_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        user_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    if action == "add":
        reason = " ".join(context.args[2:]) if len(context.args) > 2 else "Добавлен вручную."
        await db.add_to_blacklist(target_id, reason)
        await db.log_action("blacklist_add", target_id, update.effective_user.id, reason)
        await message.reply_html(
            f"☠️ <b>Пользователь добавлен в ЧС</b>\n\n"
            f"👤 <b>{user_name}</b>\n"
            f"🆔 {username_text}\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"🛑 При попытке вернуться будет автоматически забанен"
        )
        return

    await db.remove_from_blacklist(target_id)
    await db.log_action("blacklist_remove", target_id, update.effective_user.id)
    await message.reply_html(
        f"♻️ <b>Пользователь удалён из ЧС</b>\n\n"
        f"👤 <b>{user_name}</b>\n"
        f"🆔 {username_text}\n"
        f"✅ Теперь может входить в чат"
    )


@error_handler("setlevel")
async def cmd_setlevel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Устанавливает уровень администратора для пользователя."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    if len(context.args) < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/setlevel @username &lt;уровень&gt;</code>\n\n"
            "📊 <b>Уровни:</b>\n"
            "• <code>0</code> — 👤 Пользователь\n"
            "• <code>1</code> — 🛡️ Модератор (может мутить)\n"
            "• <code>2</code> — ⭐ Старший модератор (может банить, мутить)\n"
            "• <code>3</code> — 👑 Администратор (все права)\n"
            "• <code>4</code> — 🌟 Суперпользователь (нельзя понизить)\n\n"
            "💡 Примеры:\n"
            "• <code>/setlevel @username 2</code>\n"
            "• Ответьте на сообщение и напишите <code>/setlevel 2</code>"
        )
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            "• <code>/setlevel @username 2</code>\n"
            "• Ответьте на сообщение и напишите <code>/setlevel 2</code>"
        )
        return

    # Уровень - это первый аргумент, если был ответ, иначе второй
    level_arg_index = 0 if message.reply_to_message else 1
    
    if len(context.args) <= level_arg_index:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📊 Укажите уровень (0-3)."
        )
        return

    try:
        new_level = int(context.args[level_arg_index])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Уровень должен быть числом."
        )
        return

    if new_level < 0 or new_level > ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            f"📊 Уровень должен быть от 0 до {ADMIN_LEVEL_SUPERUSER}."
        )
        return

    # Проверяем, что нельзя понизить суперпользователя
    target_level = await get_user_level(target_id, chat.id, context)
    if target_level == ADMIN_LEVEL_SUPERUSER and new_level < ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🌟 Нельзя понизить уровень суперпользователя."
        )
        return

    # Проверяем, что нельзя повысить до суперпользователя (только через конфиг)
    if new_level == ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🌟 Уровень суперпользователя можно установить только через конфигурацию бота."
        )
        return

    # Проверяем, что нельзя изменить уровень пользователя с более высоким уровнем
    moderator_level = await get_user_level(update.effective_user.id, chat.id, context)
    if target_level >= moderator_level and target_id != update.effective_user.id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔒 Вы не можете изменить уровень пользователя с равным или более высоким уровнем."
        )
        return

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.set_admin_level(target_id, chat.id, new_level)
    await db.log_action(
        "set_level",
        target_id,
        update.effective_user.id,
        f"Установлен уровень {new_level}",
    )

    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    await message.reply_html(
        f"✅ <b>Уровень установлен</b>\n\n"
        f"👤 Пользователь: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📊 Новый уровень: {LEVEL_NAMES.get(new_level, f'Уровень {new_level}')}\n"
        f"📈 Было: {LEVEL_NAMES.get(target_level, f'Уровень {target_level}')}"
    )


@error_handler("level")
async def cmd_level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает уровень пользователя."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username, ответа или используем свой
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        # Если не указан, показываем свой уровень
        target_id = update.effective_user.id

    user_level = await get_user_level(target_id, chat.id, context)

    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    await message.reply_html(
        f"📊 <b>Уровень пользователя</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📈 Уровень: {LEVEL_NAMES.get(user_level, f'Уровень {user_level}')}"
    )


@error_handler("levels")
async def cmd_levels(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех администраторов с уровнями."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    db: ModerationDatabase = context.application.bot_data["db"]
    admins = await db.get_all_admins(chat.id)

    if not admins:
        await message.reply_html(
            "📊 <b>Список администраторов</b>\n\n"
            "📭 Нет пользователей с установленными уровнями.\n\n"
            "💡 Используйте <code>/setlevel</code> для назначения уровней."
        )
        return

    lines = []
    for user_id, level in admins:
        try:
            target_user = await context.bot.get_chat_member(chat.id, user_id)
            user_name = target_user.user.full_name
        except Exception:
            user_name = f"ID {user_id}"

        level_name = LEVEL_NAMES.get(level, f"Уровень {level}")
        lines.append(f"• {level_name} — <b>{user_name}</b> (<code>{user_id}</code>)")

    await message.reply_html(
        "📊 <b>Список администраторов</b>\n\n"
        f"👥 Всего: <b>{len(admins)}</b>\n\n" + "\n".join(lines)
    )


# ========== ЭКОНОМИКА ==========

# Работы для заработка
JOBS = [
    {"name": "👨‍💼 Офисный работник", "min": 50, "max": 150, "emoji": "💼"},
    {"name": "👷 Строитель", "min": 80, "max": 200, "emoji": "🏗️"},
    {"name": "👨‍🍳 Повар", "min": 60, "max": 180, "emoji": "🍳"},
    {"name": "🚕 Таксист", "min": 70, "max": 190, "emoji": "🚖"},
    {"name": "👨‍💻 Программист", "min": 100, "max": 300, "emoji": "💻"},
    {"name": "👨‍⚕️ Врач", "min": 120, "max": 280, "emoji": "⚕️"},
    {"name": "👨‍🎨 Художник", "min": 90, "max": 250, "emoji": "🎨"},
    {"name": "👨‍🔬 Учёный", "min": 150, "max": 400, "emoji": "🔬"},
]

WORK_COOLDOWN = 300  # 5 минут в секундах


@error_handler("balance")
async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает баланс пользователя."""
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    # Используем force_refresh для получения актуального баланса из БД
    balance = await economy_db.get_balance(user_id, force_refresh=True)
    
    await update.message.reply_html(
        f"💰 <b>Ваш баланс</b>\n\n"
        f"💵 <b>{balance:,}</b> монет\n\n"
        f"💡 Используйте <code>/work</code> для заработка\n"
        f"🎰 Используйте <code>/casino</code> для игры"
    )


@error_handler("work")
async def cmd_work(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Работа для заработка денег."""
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    now = int(datetime.now(timezone.utc).timestamp())
    last_work = await economy_db.get_last_work_time(user_id)
    
    if last_work and (now - last_work) < WORK_COOLDOWN:
        remaining = WORK_COOLDOWN - (now - last_work)
        minutes = remaining // 60
        seconds = remaining % 60
        await update.message.reply_html(
            f"⏰ <b>Работать можно только раз в 5 минут!</b>\n\n"
            f"⏳ Осталось: <b>{minutes} мин. {seconds} сек.</b>"
        )
        return
    
    # Выбираем случайную работу
    job = random.choice(JOBS)
    earnings = random.randint(job["min"], job["max"])
    
    new_balance = await economy_db.add_balance(
        user_id, earnings, "work", f"Работа: {job['name']}"
    )
    await economy_db.set_last_work_time(user_id, now)
    
    await update.message.reply_html(
        f"{job['emoji']} <b>Работа выполнена!</b>\n\n"
        f"💼 Работа: <b>{job['name']}</b>\n"
        f"💰 Заработано: <b>+{earnings:,}</b> монет\n"
        f"💵 Новый баланс: <b>{new_balance:,}</b> монет\n\n"
        f"⏰ Следующая работа через 5 минут"
    )


@error_handler("casino")
async def cmd_casino(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Казино с различными играми."""
    message = update.effective_message
    
    if not context.args:
        await message.reply_html(
            "🎰 <b>Казино</b>\n\n"
            "🎲 <b>Доступные игры:</b>\n"
            "• <code>/casino coin &lt;ставка&gt;</code> — подбросить монетку (x2)\n"
            "• <code>/casino dice &lt;ставка&gt;</code> — бросить кубик (x6)\n"
            "• <code>/casino slot &lt;ставка&gt;</code> — слот-машина (x10)\n"
            "• <code>/casino roulette &lt;ставка&gt; &lt;число 0-36&gt;</code> — рулетка (x36)\n\n"
            "💡 Минимальная ставка: 10 монет"
        )
        return
    
    game = context.args[0].lower()
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите ставку.\n\n"
            "💡 Пример: <code>/casino coin 100</code>"
        )
        return
    
    try:
        bet = int(context.args[1])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Ставка должна быть числом."
        )
        return
    
    if bet < 10:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная ставка: <b>10</b> монет"
        )
        return
    
    balance = await economy_db.get_balance(user_id)
    if balance < bet:
        await message.reply_html(
            "❌ <b>Недостаточно средств</b>\n\n"
            f"💰 Ваш баланс: <b>{balance:,}</b> монет\n"
            f"💵 Ставка: <b>{bet:,}</b> монет"
        )
        return
    
    # Списываем ставку
    success, new_balance = await economy_db.subtract_balance(
        user_id, bet, "casino_bet", f"Ставка в {game}"
    )
    
    if not success:
        await message.reply_html("❌ <b>Ошибка при списании средств</b>")
        return
    
    if game == "coin":
        # Подбросить монетку: 50% шанс выиграть x2
        win = random.choice([True, False])
        if win:
            prize = bet * 2
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: монетка"
            )
            await message.reply_html(
                f"🪙 <b>Монетка подброшена!</b>\n\n"
                f"🎯 Результат: <b>Орёл</b> 🦅\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🪙 <b>Монетка подброшена!</b>\n\n"
                f"🎯 Результат: <b>Решка</b> 🪙\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "dice":
        # Бросить кубик: нужно выбросить 6 для выигрыша x6
        roll = random.randint(1, 6)
        if roll == 6:
            prize = bet * 6
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: кубик"
            )
            await message.reply_html(
                f"🎲 <b>Кубик брошен!</b>\n\n"
                f"🎯 Результат: <b>{roll}</b> 🎲\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 5:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎲 <b>Кубик брошен!</b>\n\n"
                f"🎯 Результат: <b>{roll}</b> 🎲\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💡 Нужно было выбросить 6!\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "slot":
        # Слот-машина: нужно 3 одинаковых символа для выигрыша x10
        symbols = ["🍒", "🍋", "🍊", "🍇", "🔔", "⭐"]
        result = [random.choice(symbols) for _ in range(3)]
        
        if result[0] == result[1] == result[2]:
            prize = bet * 10
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: слот"
            )
            await message.reply_html(
                f"🎰 <b>Слот-машина!</b>\n\n"
                f"🎯 Результат: {' '.join(result)}\n"
                f"🎉 <b>ДЖЕКПОТ!</b>\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 9:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎰 <b>Слот-машина!</b>\n\n"
                f"🎯 Результат: {' '.join(result)}\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "roulette":
        if len(context.args) < 3:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "📝 Укажите число от 0 до 36.\n\n"
                "💡 Пример: <code>/casino roulette 100 7</code>"
            )
            return
        
        try:
            chosen = int(context.args[2])
        except ValueError:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "🔢 Число должно быть от 0 до 36."
            )
            return
        
        if chosen < 0 or chosen > 36:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "🔢 Число должно быть от 0 до 36."
            )
            return
        
        # Рулетка: выигрыш x36 если угадали число
        result = random.randint(0, 36)
        if chosen == result:
            prize = bet * 36
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", f"Выигрыш: рулетка ({result})"
            )
            await message.reply_html(
                f"🎡 <b>Рулетка!</b>\n\n"
                f"🎯 Выпало: <b>{result}</b>\n"
                f"🎯 Ваша ставка: <b>{chosen}</b>\n"
                f"🎉 <b>ВЫИГРЫШ!</b>\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 35:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎡 <b>Рулетка!</b>\n\n"
                f"🎯 Выпало: <b>{result}</b>\n"
                f"🎯 Ваша ставка: <b>{chosen}</b>\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    else:
        await message.reply_html(
            "❌ <b>Неизвестная игра</b>\n\n"
            "🎲 Доступные игры: coin, dice, slot, roulette"
        )


@error_handler("pay")
async def cmd_pay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Перевести деньги другому пользователю."""
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/pay @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/pay @username 1000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    if target_id == update.effective_user.id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🚫 Нельзя переводить деньги самому себе!"
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для перевода."
        )
        return
    
    if amount < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная сумма перевода: <b>1</b> монета"
        )
        return
    
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    balance = await economy_db.get_balance(user_id)
    if balance < amount:
        await message.reply_html(
            "❌ <b>Недостаточно средств</b>\n\n"
            f"💰 Ваш баланс: <b>{balance:,}</b> монет"
        )
        return
    
    # Переводим деньги
    success, sender_balance = await economy_db.subtract_balance(
        user_id, amount, "transfer_out", f"Перевод пользователю {target_id}", target_id
    )
    if not success:
        await message.reply_html("❌ <b>Ошибка при переводе</b>")
        return
    
    receiver_balance = await economy_db.add_balance(
        target_id, amount, "transfer_in", f"Перевод от пользователя {user_id}", user_id
    )
    
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Перевод выполнен</b>\n\n"
        f"👤 Получатель: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш баланс: <b>{sender_balance:,}</b> монет"
    )
    
    # Отправляем уведомление получателю в личку
    try:
        sender_user = await context.bot.get_chat_member(chat.id, user_id)
        sender_name = sender_user.user.full_name
        sender_username = sender_user.user.username
    except Exception:
        sender_name = f"ID {user_id}"
        sender_username = None
    
    sender_display = f"@{sender_username}" if sender_username else sender_name
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Вам переведены деньги</b>\n\n"
        f"👤 Отправитель: <b>{sender_display}</b>\n"
        f"💵 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш новый баланс: <b>{receiver_balance:,}</b> монет",
        chat_title,
    )


@error_handler("top")
async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает топ пользователей по балансу."""
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    top_users = await economy_db.get_top_balance(limit=10)
    
    if not top_users:
        await update.message.reply_html(
            "📊 <b>Топ богачей</b>\n\n"
            "📭 Пока никого нет в рейтинге."
        )
        return
    
    lines = []
    chat = update.effective_chat
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
    
    for idx, (user_id, balance) in enumerate(top_users):
        try:
            target_user = await context.bot.get_chat_member(chat.id, user_id)
            user_name = target_user.user.full_name
            username = target_user.user.username
        except Exception:
            user_name = f"ID {user_id}"
            username = None
        
        medal = medals[idx] if idx < len(medals) else f"{idx + 1}."
        username_display = f"@{username}" if username else user_name
        lines.append(f"{medal} <b>{username_display}</b> — <b>{balance:,}</b> 💰")
    
    await update.message.reply_html(
        "📊 <b>Топ богачей</b>\n\n" + "\n".join(lines)
    )


# ========== АДМИНСКИЕ КОМАНДЫ ЭКОНОМИКИ ==========

@error_handler("give")
async def cmd_give(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выдать валюту пользователю (только для админов уровня 3+)."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_ADMIN):
        return
    
    message = update.effective_message
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/give @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/give @username 1000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для выдачи."
        )
        return
    
    if amount < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная сумма: <b>1</b> монета"
        )
        return
    
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    admin_id = update.effective_user.id
    
    new_balance = await economy_db.add_balance(
        target_id,
        amount,
        "admin_give",
        f"Выдано администратором {admin_id}",
    )
    
    # Логируем действие
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.log_action(
        "give_currency",
        target_id,
        admin_id,
        f"Выдано {amount} монет через /give",
    )
    
    try:
        target_user = await context.bot.get_chat_member(update.effective_chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Валюта выдана</b>\n\n"
        f"👤 Получатель: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Новый баланс: <b>{new_balance:,}</b> монет"
    )
    
    # Отправляем уведомление в личку
    chat = update.effective_chat
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Вам выдана валюта</b>\n\n"
        f"💵 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш новый баланс: <b>{new_balance:,}</b> монет\n\n"
        f"👤 Выдано администратором",
        chat_title,
    )


@error_handler("setbalance")
async def cmd_setbalance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Установить баланс пользователя (только для суперпользователей)."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_SUPERUSER):
        return
    
    message = update.effective_message
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/setbalance @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/setbalance @username 5000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для установки."
        )
        return
    
    if amount < 0:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Баланс не может быть отрицательным."
        )
        return
    
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    admin_id = update.effective_user.id
    
    await economy_db.set_balance(
        target_id,
        amount,
        "admin_set",
        f"Баланс установлен администратором {admin_id}",
    )
    
    # Логируем действие
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.log_action(
        "set_balance",
        target_id,
        admin_id,
        f"Баланс установлен на {amount} через /setbalance",
    )
    
    try:
        target_user = await context.bot.get_chat_member(update.effective_chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Баланс установлен</b>\n\n"
        f"👤 Пользователь: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Новый баланс: <b>{amount:,}</b> монет"
    )
    
    # Отправляем уведомление в личку
    chat = update.effective_chat
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Ваш баланс был изменён</b>\n\n"
        f"💎 Новый баланс: <b>{amount:,}</b> монет\n\n"
        f"👤 Изменено администратором",
        chat_title,
    )


@error_handler("logger")
async def cmd_logger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скрытая команда для просмотра всех изменений в базе данных. Только для суперпользователей."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_SUPERUSER):
        return
    
    message = update.effective_message
    db: ModerationDatabase = context.application.bot_data["db"]
    
    # Получаем параметры (тип логов и лимит)
    log_type = "all"
    limit = 20
    
    if context.args:
        # Первый аргумент - тип логов
        log_type = context.args[0].lower()
        
        # Второй аргумент - лимит (если есть и это число)
        if len(context.args) > 1:
            try:
                limit = int(context.args[1])
            except ValueError:
                pass  # Если не число, используем дефолтный лимит
    
    if limit > 100:
        limit = 100  # Максимальный лимит
    if limit < 1:
        limit = 1  # Минимальный лимит
    
    result_text = f"📊 <b>Логи базы данных</b>\n\n"
    
    if log_type in ["all", "audit", "actions"]:
        # Логи действий модерации
        audit_logs = await db.get_audit_log(limit)
        result_text += f"🔍 <b>Логи действий модерации</b> (последние {len(audit_logs)}):\n\n"
        
        if audit_logs:
            for log in audit_logs[:10]:  # Показываем первые 10
                action = log.get("action", "unknown")
                target_id = log.get("target_user_id", 0)
                moderator_id = log.get("moderator_id", 0)
                metadata = log.get("metadata", "")
                created_at = log.get("created_at", "")
                
                # Формируем текст для цитаты
                quote_text = (
                    f"🔧 <b>Действие:</b> {action}\n"
                    f"👤 <b>Цель:</b> <code>{target_id}</code>\n"
                    f"🛡️ <b>Модератор:</b> <code>{moderator_id}</code>\n"
                    f"🕐 <b>Время:</b> {created_at}"
                )
                if metadata:
                    quote_text += f"\n📝 <b>Доп. инфо:</b> {metadata[:50]}"
                
                result_text += f"<blockquote>{quote_text}</blockquote>\n\n"
        else:
            result_text += "Нет записей\n\n"
    
    if log_type in ["all", "errors"]:
        # Логи ошибок
        error_logs = await db.get_error_logs(limit)
        result_text += f"❌ <b>Логи ошибок</b> (последние {len(error_logs)}):\n\n"
        
        if error_logs:
            for log in error_logs[:10]:  # Показываем первые 10
                error_id = log.get("id", 0)
                error_type = log.get("error_type", "Unknown")
                error_message = log.get("error_message", "")[:100]
                command = log.get("command", "N/A")
                user_id = log.get("user_id", 0)
                created_at = log.get("created_at", "")
                
                # Формируем текст для цитаты
                quote_text = (
                    f"🔴 <b>#{error_id}</b> {error_type}\n"
                    f"📝 <b>Сообщение:</b> {error_message}\n"
                    f"🔧 <b>Команда:</b> {command}\n"
                )
                if user_id:
                    quote_text += f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                quote_text += f"🕐 <b>Время:</b> {created_at}"
                
                result_text += f"<blockquote>{quote_text}</blockquote>\n\n"
        else:
            result_text += "Нет записей\n\n"
    
    result_text += (
        f"\n💡 <b>Использование:</b>\n"
        f"<code>/logger</code> - все логи\n"
        f"<code>/logger audit</code> - только действия модерации\n"
        f"<code>/logger errors</code> - только ошибки\n"
        f"<code>/logger all 50</code> - все логи (50 записей)"
    )
    
    await message.reply_html(result_text)


# Предзагруженные тексты для help меню (для ускорения)
HELP_TEXTS = {
    "help_main": {
        "text": (
            "👋 <b>Добро пожаловать в мои команды!</b>\n\n"
            "🛡️ Я <b>Страж Чата</b> — ваш помощник в модерации и развлечениях.\n\n"
            "📌 <b>Доступные разделы:</b>\n"
            "🔨 Модерация — управление пользователями\n"
            "💰 Экономика — заработок и казино\n"
            "🎫 Тикеты — система поддержки\n"
            "📋 Чёрный список — управление ЧС\n"
            "👥 Уровни админов — система прав\n\n"
            "📌 Выберите раздел, чтобы узнать больше:"
        ),
        "keyboard": [
            [
                InlineKeyboardButton("🔨 Модерация", callback_data="help_moderation"),
                InlineKeyboardButton("💰 Экономика", callback_data="help_economy"),
            ],
            [
                InlineKeyboardButton("🎫 Тикеты", callback_data="help_tickets"),
                InlineKeyboardButton("📋 Чёрный список", callback_data="help_blacklist"),
            ],
            [
                InlineKeyboardButton("👥 Уровни админов", callback_data="help_levels"),
            ],
        ],
    },
    "help_moderation": {
        "text": (
            "🔨 <b>Модерация</b>\n\n"
            "🚫 <code>/ban [причина]</code>\n"
            "Бан по ответу, добавление в ЧС\n"
            "📊 Требуется: ⭐ Старший модератор\n\n"
            "✅ <code>/unban @username</code>\n"
            "Снять бан и удалить из ЧС\n"
            "📊 Требуется: ⭐ Старший модератор\n\n"
            "🔇 <code>/mute &lt;минуты&gt; [причина]</code>\n"
            "Мут по ответу или @username\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "🔊 <code>/unmute</code>\n"
            "Снять мут по ответу или @username\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "💡 Все команды работают с @username или по ответу на сообщение"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_economy": {
        "text": (
            "💰 <b>Экономика</b>\n\n"
            "💵 <code>/balance</code>\n"
            "Показать ваш баланс\n\n"
            "💼 <code>/work</code>\n"
            "Работать для заработка денег\n"
            "⏰ Кулдаун: 5 минут\n\n"
            "🎰 <code>/casino</code>\n"
            "Казино с различными играми:\n"
            "• <code>/casino coin &lt;ставка&gt;</code> — монетка (x2)\n"
            "• <code>/casino dice &lt;ставка&gt;</code> — кубик (x6)\n"
            "• <code>/casino slot &lt;ставка&gt;</code> — слот (x10)\n"
            "• <code>/casino roulette &lt;ставка&gt; &lt;0-36&gt;</code> — рулетка (x36)\n\n"
            "💸 <code>/pay @username &lt;сумма&gt;</code>\n"
            "Перевести деньги другому пользователю\n\n"
            "📊 <code>/top</code>\n"
            "Топ-10 богачей\n\n"
            "💡 Минимальная ставка в казино: 10 монет"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_blacklist": {
        "text": (
            "📋 <b>Чёрный список</b>\n\n"
            "📜 <code>/blacklist</code>\n"
            "Журнал действий (последние 10)\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "📋 <code>/blacklist list</code>\n"
            "Показать чёрный список\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "➕ <code>/blacklist add @username [причина]</code>\n"
            "Добавить пользователя в ЧС\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "➖ <code>/blacklist remove @username</code>\n"
            "Удалить пользователя из ЧС\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "💡 Пользователи из ЧС автоматически банится при попытке вернуться"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_levels": {
        "text": (
            "👥 <b>Уровни администраторов</b>\n\n"
            "📊 <b>Система уровней:</b>\n"
            "• <code>0</code> — 👤 Пользователь\n"
            "• <code>1</code> — 🛡️ Модератор (может мутить)\n"
            "• <code>2</code> — ⭐ Старший модератор (может банить, мутить)\n"
            "• <code>3</code> — 👑 Администратор (все права)\n"
            "• <code>4</code> — 🌟 Суперпользователь\n\n"
            "📊 <code>/level [@username]</code>\n"
            "Показать уровень пользователя\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "📋 <code>/levels</code>\n"
            "Список всех администраторов с уровнями\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "⚙️ <code>/setlevel @username &lt;уровень&gt;</code>\n"
            "Установить уровень пользователю\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "💡 Уровни можно повышать и понижать"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_tickets": {
        "text": (
            "🎫 <b>Тикеты поддержки</b>\n\n"
            "📝 <b>Для пользователей:</b>\n\n"
            "🎫 <code>/ticket [тема] [сообщение]</code>\n"
            "Создать новый тикет поддержки\n"
            "💡 <b>Пример:</b> <code>/ticket Проблема с ботом Не работает команда /work</code>\n\n"
            "📋 <code>/mytickets</code>\n"
            "Показать все ваши тикеты и их статусы\n\n"
            "💬 <code>/ticketreply [номер] [сообщение]</code>\n"
            "Добавить ответ в тикет\n"
            "💡 <b>Пример:</b> <code>/ticketreply 1 Уточняю детали проблемы</code>\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "🔧 <b>Для администраторов:</b>\n\n"
            "📊 <code>/tickets</code>\n"
            "Показать все тикеты системы\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "🔒 <code>/ticketclose [номер]</code>\n"
            "Закрыть тикет\n"
            "💡 <b>Пример:</b> <code>/ticketclose 5</code>\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "👤 <code>/ticketassign [номер] [admin_id]</code>\n"
            "Назначить тикет администратору\n"
            "💡 <b>Пример:</b> <code>/ticketassign 5 123456789</code>\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "💡 <b>Тикеты</b> позволяют обращаться за помощью к администраторам. Все тикеты приватны и видны только вам и администраторам."
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
}


@error_handler("help")
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает главное меню с кнопками (оптимизировано)."""
    # Используем предзагруженные данные для ускорения
    help_data = HELP_TEXTS["help_main"]
    reply_markup = InlineKeyboardMarkup(help_data["keyboard"])
    
    await update.message.reply_html(
        help_data["text"],
        reply_markup=reply_markup,
    )


async def help_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик нажатий на кнопки меню помощи (оптимизирован)."""
    query = update.callback_query
    if not query:
        return
    
    # Быстрый ответ пользователю (кэшируем на 5 секунд)
    await query.answer(cache_time=5)
    
    # Получаем данные из предзагруженного словаря
    help_data = HELP_TEXTS.get(query.data)
    if not help_data:
        return
    
    try:
        # Создаём клавиатуру
        reply_markup = InlineKeyboardMarkup(help_data["keyboard"])
        
        # Редактируем сообщение
        await query.edit_message_text(
            help_data["text"],
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"Ошибка при обработке help callback {query.data}: {e}", exc_info=True)
        # Пытаемся отправить новое сообщение, если редактирование не удалось
        try:
            await query.message.reply_html(
                help_data["text"],
                reply_markup=InlineKeyboardMarkup(help_data["keyboard"]),
            )
        except Exception:
            pass


async def unmute_job(context: CallbackContext) -> None:
    data = context.job.data or {}
    chat_id = data.get("chat_id")
    user_id = data.get("user_id")

    if not chat_id or not user_id:
        return

    await _lift_restrictions(context, chat_id, user_id)

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_mute(user_id, chat_id)
    await db.log_action("auto_unmute", user_id, moderator_id=0)
    
    # Отправляем уведомление в личку о автоматическом снятии мута
    try:
        chat = await context.bot.get_chat(chat_id)
        chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
        await send_private_notification(
            context,
            user_id,
            f"🔊 <b>Мут автоматически снят</b>\n\n"
            f"✅ Время мута истекло. Вы снова можете писать в чате.",
            chat_title,
        )
    except Exception as e:
        logger.debug(f"Не удалось отправить уведомление о автоматическом снятии мута пользователю {user_id}: {e}")


async def _lift_restrictions(context: CallbackContext, chat_id: int, user_id: int) -> None:
    await context.bot.restrict_chat_member(
        chat_id,
        user_id,
        permissions=_build_default_permissions(),
    )


async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Приветствует новых участников группы."""
    if not update.message or not update.message.new_chat_members:
        return

    chat = update.effective_chat
    if not chat:
        return

    db: ModerationDatabase = context.application.bot_data["db"]

    for new_member in update.message.new_chat_members:
        # Пропускаем ботов
        if new_member.is_bot:
            continue

        user_id = new_member.id

        # Проверяем чёрный список
        if await db.is_blacklisted(user_id):
            await context.bot.ban_chat_member(chat.id, user_id)
            await db.log_action("auto_ban_rejoin", user_id, moderator_id=0)
            try:
                await context.bot.send_message(
                    chat.id,
                    f"🛑 <b>Автоматический бан</b>\n\n"
                    f"👤 Пользователь <code>{user_id}</code> попытался войти в чат,\n"
                    f"но числится в чёрном списке.\n\n"
                    f"🚫 Бан применён автоматически",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            continue

        # Приветствуем нового участника
        welcome_messages = [
            f"👋 <b>Добро пожаловать, {new_member.full_name}!</b>\n\n"
            f"🎉 Рады видеть тебя в нашем чате!\n"
            f"📖 Ознакомься с правилами и приятного общения!",
            
            f"🌟 <b>Новый участник!</b>\n\n"
            f"👋 Привет, <b>{new_member.full_name}</b>!\n"
            f"💬 Добро пожаловать в наш дружный чат!",
            
            f"🎊 <b>Приветствуем нового участника!</b>\n\n"
            f"👤 <b>{new_member.full_name}</b>\n"
            f"✨ Рады видеть тебя здесь!",
        ]

        welcome_text = random.choice(welcome_messages)

        try:
            await context.bot.send_message(
                chat.id,
                welcome_text,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


# ========== Команды для тикетов поддержки ==========

async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Создаёт новый тикет поддержки."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not context.args or len(context.args) < 2:
        await update.message.reply_html(
            "🎫 <b>Создание тикета поддержки</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticket [тема] [сообщение]</code>\n\n"
            "💡 <b>Пример:</b>\n"
            "<code>/ticket Проблема с ботом Не работает команда /work</code>\n\n"
            "🔒 Тикеты видны только вам и администраторам."
        )
        return
    
    subject = context.args[0]
    message_text = " ".join(context.args[1:])
    chat_id = update.effective_chat.id if update.effective_chat else None
    
    try:
        ticket_id = await db.create_ticket(user_id, subject, message_text, chat_id)
        await update.message.reply_html(
            f"✅ <b>Тикет создан!</b>\n\n"
            f"🎫 <b>Номер тикета:</b> <code>#{ticket_id}</code>\n"
            f"📋 <b>Тема:</b> {subject}\n\n"
            f"💬 Администраторы рассмотрят ваш запрос в ближайшее время.\n"
            f"📝 Используйте <code>/mytickets</code> для просмотра ваших тикетов."
        )
        
        # Уведомляем администраторов
        settings: BotSettings = context.application.bot_data["settings"]
        for admin_id in settings.superuser_ids:
            try:
                await context.bot.send_message(
                    admin_id,
                    f"🎫 <b>Новый тикет поддержки</b>\n\n"
                    f"🆔 <b>Номер:</b> <code>#{ticket_id}</code>\n"
                    f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                    f"📋 <b>Тема:</b> {subject}\n"
                    f"💬 <b>Сообщение:</b> {message_text}\n\n"
                    f"🔧 Используйте <code>/tickets</code> для управления тикетами.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Ошибка при создании тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при создании тикета. Попробуйте позже.")


async def cmd_mytickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает тикеты пользователя."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    status_filter = context.args[0] if context.args else None
    tickets = await db.get_user_tickets(user_id, status_filter)
    
    if not tickets:
        status_text = f" со статусом '{status_filter}'" if status_filter else ""
        await update.message.reply_html(
            f"📭 <b>Ваши тикеты{status_text}</b>\n\n"
            f"У вас пока нет тикетов{status_text}."
        )
        return
    
    lines = []
    status_emoji = {"open": "🟢", "in_progress": "🟡", "closed": "🔴", "pending": "🟠"}
    
    for ticket in tickets:
        status = ticket.get("status", "open")
        emoji = status_emoji.get(status, "⚪")
        lines.append(
            f"{emoji} <b>#{ticket['id']}</b> — {ticket['subject']}\n"
            f"   📅 {ticket['created_at'][:16] if ticket.get('created_at') else 'N/A'}"
        )
    
    await update.message.reply_html(
        f"📋 <b>Ваши тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте <code>/ticketreply [номер] [сообщение]</code> для ответа."
    )


async def cmd_ticketreply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет ответ в тикет."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not context.args or len(context.args) < 2:
        await update.message.reply_html(
            "💬 <b>Ответ на тикет</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketreply [номер] [сообщение]</code>\n\n"
            "💡 <b>Пример:</b>\n"
            "<code>/ticketreply 1 Дополнительная информация</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
        message_text = " ".join(context.args[1:])
    except ValueError:
        await update.message.reply_text("❌ Неверный номер тикета.")
        return
    
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    if ticket["user_id"] != user_id:
        # Проверяем, является ли пользователь администратором
        settings: BotSettings = context.application.bot_data["settings"]
        if user_id not in settings.superuser_ids:
            await update.message.reply_text("❌ У вас нет доступа к этому тикету.")
            return
    
    try:
        await db.add_ticket_message(ticket_id, user_id, message_text, is_internal=(user_id != ticket["user_id"]))
        await update.message.reply_text(f"✅ Сообщение добавлено в тикет #{ticket_id}")
        
        # Уведомляем другую сторону
        if user_id == ticket["user_id"]:
            # Пользователь ответил - уведомляем админа
            if ticket.get("assigned_to"):
                try:
                    await context.bot.send_message(
                        ticket["assigned_to"],
                        f"💬 <b>Новый ответ в тикете #{ticket_id}</b>\n\n"
                        f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                        f"💬 <b>Сообщение:</b> {message_text}",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass
        else:
            # Админ ответил - уведомляем пользователя
            try:
                await context.bot.send_message(
                    ticket["user_id"],
                    f"💬 <b>Ответ по тикету #{ticket_id}</b>\n\n"
                    f"💬 <b>Сообщение:</b> {message_text}",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Ошибка при добавлении сообщения в тикет: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении сообщения.")


async def cmd_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает все тикеты (только для администраторов)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    status_filter = context.args[0] if context.args else None
    tickets = await db.get_all_tickets(status=status_filter, limit=20)
    
    if not tickets:
        await update.message.reply_html("📭 Нет тикетов.")
        return
    
    lines = []
    status_emoji = {"open": "🟢", "in_progress": "🟡", "closed": "🔴", "pending": "🟠"}
    priority_emoji = {"low": "🟢", "normal": "🟡", "high": "🔴", "urgent": "🚨"}
    
    for ticket in tickets:
        status = ticket.get("status", "open")
        priority = ticket.get("priority", "normal")
        emoji_status = status_emoji.get(status, "⚪")
        emoji_priority = priority_emoji.get(priority, "⚪")
        assigned = f"👤 {ticket['assigned_to']}" if ticket.get("assigned_to") else "⏳ Не назначен"
        lines.append(
            f"{emoji_status} <b>#{ticket['id']}</b> {emoji_priority} {ticket['subject']}\n"
            f"   👤 Пользователь: <code>{ticket['user_id']}</code> | {assigned}\n"
            f"   📅 {ticket['created_at'][:16] if ticket.get('created_at') else 'N/A'}"
        )
    
    await update.message.reply_html(
        f"📋 <b>Все тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте:\n"
        f"<code>/ticketclose [номер]</code> - закрыть тикет\n"
        f"<code>/ticketassign [номер] [admin_id]</code> - назначить тикет"
    )


async def cmd_ticketclose(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Закрывает тикет (только для администраторов)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "🔒 <b>Закрытие тикета</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketclose [номер]</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Неверный номер тикета.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    ticket = await db.get_ticket(ticket_id)
    
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    try:
        await db.update_ticket_status(ticket_id, "closed", assigned_to=user_id)
        await update.message.reply_text(f"✅ Тикет #{ticket_id} закрыт.")
        
        # Уведомляем пользователя
        try:
            await context.bot.send_message(
                ticket["user_id"],
                f"🔒 <b>Тикет #{ticket_id} закрыт</b>\n\n"
                f"📋 <b>Тема:</b> {ticket['subject']}\n\n"
                f"✅ Ваш тикет был закрыт администратором.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Ошибка при закрытии тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при закрытии тикета.")


# ========== Команды для управления superusers ==========

async def cmd_addsuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Добавление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/addsuperuser [user_id или @username]</code>\n\n"
            "💡 <b>Примеры:</b>\n"
            "<code>/addsuperuser 123456789</code>\n"
            "<code>/addsuperuser @username</code>"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы уже являетесь суперпользователем.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if await db.is_superuser(target_id):
        await update.message.reply_text(f"✅ Пользователь <code>{target_id}</code> уже является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.add_superuser(target_id, added_by=user_id, notes=f"Added by {user_id}")
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь добавлен!</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➕ Добавлен пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем нового superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"🌟 <b>Вы стали суперпользователем!</b>\n\n"
                    f"✅ Вам предоставлены права суперпользователя бота.\n"
                    f"🔧 Теперь вы можете использовать все административные команды.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при добавлении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")


async def cmd_removesuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Удаление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/removesuperuser [user_id или @username]</code>\n\n"
            "⚠️ <b>Внимание:</b> Это действие нельзя отменить!"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы не можете удалить себя из superusers.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not await db.is_superuser(target_id):
        await update.message.reply_text(f"❌ Пользователь <code>{target_id}</code> не является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.remove_superuser(target_id)
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь удалён</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➖ Удалён пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем удалённого superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"⚠️ <b>Права суперпользователя отозваны</b>\n\n"
                    f"❌ Вы больше не являетесь суперпользователем бота.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при удалении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")


async def cmd_listsuperusers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех суперпользователей (только для superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    superusers = await db.get_superusers()
    
    if not superusers:
        await update.message.reply_html("📭 Нет суперпользователей в базе данных.")
        return
    
    lines = []
    for su_id in superusers:
        info = await db.get_superuser_info(su_id)
        added_by = info.get("added_by") if info else None
        added_at = info.get("added_at")[:16] if info and info.get("added_at") else "N/A"
        
        try:
            user_info = await context.bot.get_chat(su_id)
            username = f"@{user_info.username}" if user_info.username else user_info.full_name
        except Exception:
            username = f"ID {su_id}"
        
        added_by_text = f" | Добавлен: <code>{added_by}</code>" if added_by else ""
        lines.append(
            f"🌟 <b>{username}</b> (<code>{su_id}</code>)\n"
            f"   📅 {added_at}{added_by_text}"
        )
    
    await update.message.reply_html(
        f"👑 <b>Список суперпользователей</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте:\n"
        f"<code>/addsuperuser [id]</code> - добавить\n"
        f"<code>/removesuperuser [id]</code> - удалить"
    )


# ========== Команды для управления superusers ==========

async def cmd_addsuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Добавление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/addsuperuser [user_id или @username]</code>\n\n"
            "💡 <b>Примеры:</b>\n"
            "<code>/addsuperuser 123456789</code>\n"
            "<code>/addsuperuser @username</code>"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы уже являетесь суперпользователем.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if await db.is_superuser(target_id):
        await update.message.reply_text(f"✅ Пользователь <code>{target_id}</code> уже является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.add_superuser(target_id, added_by=user_id, notes=f"Added by {user_id}")
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь добавлен!</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➕ Добавлен пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем нового superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"🌟 <b>Вы стали суперпользователем!</b>\n\n"
                    f"✅ Вам предоставлены права суперпользователя бота.\n"
                    f"🔧 Теперь вы можете использовать все административные команды.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при добавлении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")


async def cmd_removesuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Удаление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/removesuperuser [user_id или @username]</code>\n\n"
            "⚠️ <b>Внимание:</b> Это действие нельзя отменить!"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы не можете удалить себя из superusers.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not await db.is_superuser(target_id):
        await update.message.reply_text(f"❌ Пользователь <code>{target_id}</code> не является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.remove_superuser(target_id)
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь удалён</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➖ Удалён пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем удалённого superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"⚠️ <b>Права суперпользователя отозваны</b>\n\n"
                    f"❌ Вы больше не являетесь суперпользователем бота.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при удалении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")


async def cmd_listsuperusers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех суперпользователей (только для superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    superusers = await db.get_superusers()
    
    if not superusers:
        await update.message.reply_html("📭 Нет суперпользователей в базе данных.")
        return
    
    lines = []
    for su_id in superusers:
        info = await db.get_superuser_info(su_id)
        added_by = info.get("added_by") if info else None
        added_at = info.get("added_at")[:16] if info and info.get("added_at") else "N/A"
        
        try:
            user_info = await context.bot.get_chat(su_id)
            username = f"@{user_info.username}" if user_info.username else user_info.full_name
        except Exception:
            username = f"ID {su_id}"
        
        added_by_text = f" | Добавлен: <code>{added_by}</code>" if added_by else ""
        lines.append(
            f"🌟 <b>{username}</b> (<code>{su_id}</code>)\n"
            f"   📅 {added_at}{added_by_text}"
        )
    
    await update.message.reply_html(
        f"👑 <b>Список суперпользователей</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте:\n"
        f"<code>/addsuperuser [id]</code> - добавить\n"
        f"<code>/removesuperuser [id]</code> - удалить"
    )


async def cmd_ticketassign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Назначает тикет администратору (только для суперпользователей)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args or len(context.args) < 2:
        await update.message.reply_html(
            "👤 <b>Назначение тикета</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketassign [номер] [admin_id]</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
        admin_id = int(context.args[1])
    except ValueError:
        await update.message.reply_text("❌ Неверные параметры.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    ticket = await db.get_ticket(ticket_id)
    
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    try:
        await db.assign_ticket(ticket_id, admin_id)
        await db.update_ticket_status(ticket_id, "in_progress", assigned_to=admin_id)
        await update.message.reply_text(f"✅ Тикет #{ticket_id} назначен администратору {admin_id}.")
        
        # Уведомляем назначенного администратора
        try:
            await context.bot.send_message(
                admin_id,
                f"🎫 <b>Тикет назначен вам</b>\n\n"
                f"🆔 <b>Номер:</b> <code>#{ticket_id}</code>\n"
                f"📋 <b>Тема:</b> {ticket['subject']}\n"
                f"👤 <b>Пользователь:</b> <code>{ticket['user_id']}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Ошибка при назначении тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при назначении тикета.")


async def watch_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    member = update.chat_member
    if not member:
        return

    if member.new_chat_member.status not in {ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED}:
        return

    user_id = member.new_chat_member.user.id
    chat_id = member.chat.id

    db: ModerationDatabase = context.application.bot_data["db"]
    if await db.is_blacklisted(user_id):
        await context.bot.ban_chat_member(chat_id, user_id)
        await db.log_action("auto_ban_rejoin", user_id, moderator_id=0)

        try:
            await context.bot.send_message(
                chat_id,
                f"🛑 <b>Автоматический бан</b>\n\n"
                f"👤 Пользователь <code>{user_id}</code> попытался вернуться в чат,\n"
                f"но числится в чёрном списке.\n\n"
                f"🚫 Бан применён автоматически",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


def register_handlers(
    application: Application,
    settings: BotSettings,
    db: ModerationDatabase,
    economy_db: EconomyDatabase,
) -> None:
    application.bot_data["db"] = db
    application.bot_data["economy_db"] = economy_db
    application.bot_data["settings"] = settings
    application.superusers = set(settings.superuser_ids)
    
    # Функция для обновления superusers в application
    async def update_superusers():
        db_superusers = await db.get_superusers()
        if db_superusers:
            application.superusers = set(db_superusers)
            settings.superuser_ids = tuple(sorted(db_superusers))
    
    application.bot_data["update_superusers"] = update_superusers

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CallbackQueryHandler(help_callback, pattern="^help_"))
    application.add_handler(CommandHandler("ban", cmd_ban))
    application.add_handler(CommandHandler("unban", cmd_unban))
    application.add_handler(CommandHandler("mute", cmd_mute))
    application.add_handler(CommandHandler("unmute", cmd_unmute))
    application.add_handler(CommandHandler("blacklist", cmd_blacklist))
    application.add_handler(CommandHandler("setlevel", cmd_setlevel))
    application.add_handler(CommandHandler("level", cmd_level))
    application.add_handler(CommandHandler("levels", cmd_levels))
    
    # Экономика
    application.add_handler(CommandHandler("balance", cmd_balance))
    application.add_handler(CommandHandler("work", cmd_work))
    application.add_handler(CommandHandler("casino", cmd_casino))
    application.add_handler(CommandHandler("pay", cmd_pay))
    application.add_handler(CommandHandler("top", cmd_top))
    
    # Админские команды экономики
    application.add_handler(CommandHandler("give", cmd_give))
    application.add_handler(CommandHandler("setbalance", cmd_setbalance))
    
    # Тикеты поддержки
    application.add_handler(CommandHandler("ticket", cmd_ticket))
    application.add_handler(CommandHandler("newticket", cmd_ticket))
    application.add_handler(CommandHandler("mytickets", cmd_mytickets))
    application.add_handler(CommandHandler("ticketreply", cmd_ticketreply))
    application.add_handler(CommandHandler("tickets", cmd_tickets))
    application.add_handler(CommandHandler("ticketclose", cmd_ticketclose))
    application.add_handler(CommandHandler("ticketassign", cmd_ticketassign))
    
    # Управление superusers
    application.add_handler(CommandHandler("addsuperuser", cmd_addsuperuser))
    application.add_handler(CommandHandler("removesuperuser", cmd_removesuperuser))
    application.add_handler(CommandHandler("listsuperusers", cmd_listsuperusers))
    
    # Скрытые команды (только для суперпользователей)
    application.add_handler(CommandHandler("logger", cmd_logger))

    application.add_handler(ChatMemberHandler(watch_new_member, ChatMemberHandler.CHAT_MEMBER))

    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))


async def schedule_existing_mutes(application: Application) -> None:
    db: ModerationDatabase = application.bot_data["db"]
    job_queue = application.job_queue
    now_ts = int(datetime.now(timezone.utc).timestamp())

    for user_id, chat_id, until_ts in await db.get_mutes():
        if not until_ts:
            continue

        delay = max(0, until_ts - now_ts)
        job_queue.run_once(
            callback=unmute_job,
            when=delay,
            data={"user_id": user_id, "chat_id": chat_id},
            name=f"unmute:{chat_id}:{user_id}",
        )

