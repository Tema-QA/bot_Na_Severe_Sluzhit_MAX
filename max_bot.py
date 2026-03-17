import os
import re
import time
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple, List

import httpx


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger("max_bot")

MAX_API_BASE_URL = "https://platform-api.max.ru"

MAX_BOT_TOKEN = os.environ.get("MAX_BOT_TOKEN") or os.environ.get("BOT_TOKEN")
HR_CHAT_ID = int(os.environ.get("MAX_HR_CHAT_ID") or os.environ.get("HR_CHAT_ID") or "0")

if not MAX_BOT_TOKEN or HR_CHAT_ID == 0:
    raise RuntimeError(
        "Missing env vars: MAX_BOT_TOKEN and/or MAX_HR_CHAT_ID "
        "(you can also use BOT_TOKEN/HR_CHAT_ID as aliases)."
    )


# Состояния анкеты (те же, что в Telegram-версии)
WAITING_FOR_START_BUTTON, ASK_NAME, ASK_AGE, ASK_CITY, ARMY, EDU, JOB, HEALTH, LEGAL, PHONE, END = range(11)

REMINDER_INTERVAL_MINUTES = int(os.environ.get("REMINDER_INTERVAL_MINUTES") or "20")

# In-memory состояние пользователей (как в Telegram-версии)
user_data: Dict[int, Dict[str, Any]] = {}


def _now() -> datetime:
    return datetime.now()


def _inline_keyboard(button_rows: List[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [
        {
            "type": "inline_keyboard",
            "payload": {
                "buttons": button_rows,
            },
        }
    ]


def _main_menu_attachments() -> List[Dict[str, Any]]:
    # В MAX используем inline-кнопки вместо ReplyKeyboard
    return _inline_keyboard(
        [
            [
                {"type": "callback", "text": "Помощь", "payload": "help"},
                {"type": "callback", "text": "Закрыть", "payload": "close"},
            ]
        ]
    )


def _start_attachments() -> List[Dict[str, Any]]:
    return _inline_keyboard([[{"type": "callback", "text": "НАЧАТЬ", "payload": "start_questionnaire"}]])


@dataclass(frozen=True)
class IncomingEvent:
    update_type: str
    user_id: Optional[int]
    chat_id: Optional[int]
    text: Optional[str]
    callback_payload: Optional[str]
    raw: Dict[str, Any]


class MaxApi:
    def __init__(self, token: str) -> None:
        self._client = httpx.Client(
            base_url=MAX_API_BASE_URL,
            headers={"Authorization": token, "Content-Type": "application/json"},
            timeout=httpx.Timeout(100.0, connect=10.0),
        )

    def close(self) -> None:
        self._client.close()

    def send_message(
        self,
        *,
        user_id: Optional[int] = None,
        chat_id: Optional[int] = None,
        text: str,
        attachments: Optional[List[Dict[str, Any]]] = None,
        text_format: Optional[str] = None,
        notify: bool = True,
    ) -> Dict[str, Any]:
        if not user_id and not chat_id:
            raise ValueError("Нужно указать user_id или chat_id")

        params: Dict[str, Any] = {}
        if user_id:
            params["user_id"] = user_id
        if chat_id:
            params["chat_id"] = chat_id

        payload: Dict[str, Any] = {"text": text, "notify": notify}
        if attachments is not None:
            payload["attachments"] = attachments
        if text_format:
            payload["format"] = text_format

        r = self._client.post("/messages", params=params, json=payload)
        r.raise_for_status()
        return r.json()

    def get_updates(
        self,
        *,
        marker: Optional[int],
        timeout_s: int = 30,
        limit: int = 100,
        types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {"timeout": timeout_s, "limit": limit}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = ",".join(types)

        r = self._client.get("/updates", params=params)
        r.raise_for_status()
        return r.json()


def _extract_event(update: Dict[str, Any]) -> IncomingEvent:
    update_type = str(update.get("update_type") or "")

    msg = update.get("message") or {}
    sender = (msg.get("sender") or {}) if isinstance(msg, dict) else {}
    recipient = (msg.get("recipient") or {}) if isinstance(msg, dict) else {}
    body = (msg.get("body") or {}) if isinstance(msg, dict) else {}

    text: Optional[str] = None
    if isinstance(body, dict):
        # По документации текст в body.text (может быть null)
        t = body.get("text")
        if isinstance(t, str):
            text = t

    user_id: Optional[int] = None
    if isinstance(sender, dict) and isinstance(sender.get("user_id"), int):
        user_id = sender["user_id"]

    chat_id: Optional[int] = None
    if isinstance(recipient, dict):
        # В диалогах может быть user_id, в чатах — chat_id (точные поля зависят от типа Recipient)
        if isinstance(recipient.get("chat_id"), int):
            chat_id = recipient["chat_id"]

    callback_payload: Optional[str] = None
    if update_type == "message_callback":
        cb = update.get("callback") or {}
        if isinstance(cb, dict):
            p = cb.get("payload")
            if isinstance(p, str):
                callback_payload = p
            cb_user = cb.get("user") or {}
            if isinstance(cb_user, dict) and isinstance(cb_user.get("user_id"), int):
                user_id = cb_user["user_id"]

    return IncomingEvent(
        update_type=update_type,
        user_id=user_id,
        chat_id=chat_id,
        text=text,
        callback_payload=callback_payload,
        raw=update,
    )


def _hr_summary(user_id: int, collected: Dict[str, Any]) -> str:
    # В MAX нет tg:// ссылок; оставляем ID и данные
    lines = ["***Новая заявка на работу***", "", f"ID пользователя: {user_id}"]
    phone = collected.get("PHONE")
    if phone:
        lines.append(f"Телефон: {phone}")
    lines.append("")
    lines.append("***Собранные данные:***")
    for k, v in collected.items():
        lines.append(f"{k}: {v}")
    return "\n".join(lines)


def _hr_cancel_summary(user_id: int, collected: Dict[str, Any]) -> str:
    lines = [
        "***Пользователь прервал заполнение анкеты***",
        "",
        f"Время прерывания: {_now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"ID пользователя: {user_id}",
    ]
    phone = collected.get("PHONE")
    if phone:
        lines.append(f"Телефон: {phone}")

    if collected:
        lines.append("")
        lines.append("***Собранные данные:***")
        for k, v in collected.items():
            lines.append(f"{k}: {v}")
    else:
        lines.append("")
        lines.append("Начальные данные не были собраны.")
    return "\n".join(lines)


def _get_target_ids(event: IncomingEvent) -> Tuple[Optional[int], Optional[int]]:
    # Для личных сообщений безопаснее отвечать по user_id. Для чатов оставляем chat_id, если понадобится.
    return event.user_id, event.chat_id


def _ensure_session(user_id: int) -> None:
    if user_id not in user_data:
        user_data[user_id] = {
            "state": WAITING_FOR_START_BUTTON,
            "data": {},
            "last_activity": _now(),
        }


def _set_state(user_id: int, state: int) -> None:
    user_data[user_id]["state"] = state
    user_data[user_id]["last_activity"] = _now()


def _handle_help(api: MaxApi, user_id: int, chat_id: Optional[int]) -> None:
    api.send_message(
        user_id=user_id,
        chat_id=chat_id,
        text="Если вам нужна помощь, пожалуйста, свяжитесь с нашим сотрудником @Buninil.",
        attachments=_main_menu_attachments(),
    )


def _handle_close(api: MaxApi, user_id: int, chat_id: Optional[int]) -> None:
    session = user_data.get(user_id)
    collected = (session or {}).get("data") or {}
    try:
        api.send_message(chat_id=HR_CHAT_ID, text=_hr_cancel_summary(user_id, collected), text_format="markdown")
    except Exception as e:
        logger.error("Не удалось отправить HR-уведомление об отмене: %s", e)

    user_data.pop(user_id, None)
    api.send_message(user_id=user_id, chat_id=chat_id, text="До свидания! Надеюсь, мы еще увидимся.")


def _start_flow(api: MaxApi, event: IncomingEvent) -> None:
    if not event.user_id:
        return
    user_id, chat_id = _get_target_ids(event)
    _ensure_session(event.user_id)
    _set_state(event.user_id, WAITING_FOR_START_BUTTON)

    welcome_message = (
        "🇷🇺Привет! 🤝\n\n"
        "Я бот, помогаю человеку 🤖. Он подключится в ближайшее время!❤️\n\n"
        "✨А пока, ответь, пожалуйста, на несколько вопросов!\n"
        "Нажмите 'НАЧАТЬ', чтобы заполнить анкету."
    )
    api.send_message(user_id=user_id, chat_id=chat_id, text=welcome_message, attachments=_start_attachments())


def _begin_questionnaire(api: MaxApi, user_id: int, chat_id: Optional[int]) -> None:
    if user_id not in user_data or user_data[user_id]["state"] != WAITING_FOR_START_BUTTON:
        api.send_message(user_id=user_id, chat_id=chat_id, text="Пожалуйста, начни сначала: напиши /start.")
        return

    _set_state(user_id, ASK_NAME)
    api.send_message(
        user_id=user_id,
        chat_id=chat_id,
        text="Начинаем анкетирование! Всего будет 8 вопросов.\n\nКак тебя зовут?🙃",
        attachments=_main_menu_attachments(),
    )


def _handle_text(api: MaxApi, user_id: int, chat_id: Optional[int], text: str) -> None:
    if user_id not in user_data:
        api.send_message(user_id=user_id, chat_id=chat_id, text="Пожалуйста, начни сначала: напиши /start.")
        return

    user_data[user_id]["last_activity"] = _now()
    state = user_data[user_id]["state"]
    collected = user_data[user_id]["data"]
    user_name = collected.get("NAME", "Незнакомец")

    # Команды текстом (на всякий случай, даже если кнопки)
    lowered = text.strip().lower()
    if lowered in ("/start", "start"):
        _start_flow(api, IncomingEvent("local_start", user_id, chat_id, text, None, {}))
        return
    if lowered in ("/cancel", "cancel", "закрыть"):
        _handle_close(api, user_id, chat_id)
        return
    if lowered == "помощь":
        _handle_help(api, user_id, chat_id)
        return

    if state == WAITING_FOR_START_BUTTON:
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text="Пожалуйста, нажмите кнопку 'НАЧАТЬ', чтобы заполнить анкету.",
            attachments=_start_attachments(),
        )
        return

    if state == ASK_NAME:
        collected["NAME"] = text
        user_name = text
        _set_state(user_id, ASK_AGE)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=f"Очень приятно, {user_name}! Сколько тебе лет?📆",
            attachments=_main_menu_attachments(),
        )
        return

    if state == ASK_AGE:
        collected["AGE"] = text
        _set_state(user_id, ASK_CITY)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=f"{user_name}, где ты живёшь?🏙",
            attachments=_main_menu_attachments(),
        )
        return

    if state == ASK_CITY:
        collected["CITY"] = text
        _set_state(user_id, ARMY)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text="Служил ли ты в армии?🫡",
            attachments=_main_menu_attachments(),
        )
        return

    if state == ARMY:
        collected["ARMY"] = text
        _set_state(user_id, EDU)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text="Какое у тебя образование? 👩‍🎓 Если среднее, укажи, сколько классов окончил.",
            attachments=_main_menu_attachments(),
        )
        return

    if state == EDU:
        collected["EDU"] = text
        _set_state(user_id, JOB)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=f"Отлично, {user_name}! Сейчас чем занимаешься в плане работы/учебы?👷🏽",
            attachments=_main_menu_attachments(),
        )
        return

    if state == JOB:
        collected["JOB"] = text
        _set_state(user_id, HEALTH)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text="Хорошо! Есть какие-либо ограничения по здоровью?👨🏼‍⚕️",
            attachments=_main_menu_attachments(),
        )
        return

    if state == HEALTH:
        collected["HEALTH"] = text
        _set_state(user_id, LEGAL)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=f"Осталось совсем чуть-чуть, {user_name}! Проблемы с правоохранительными органами были когда-нибудь?👮🏼‍♂️",
            attachments=_main_menu_attachments(),
        )
        return

    if state == LEGAL:
        collected["LEGAL"] = text
        _set_state(user_id, PHONE)
        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=(
                f"Твои ответы приняты, {user_name}! Оставь, пожалуйста, свой контактный телефон 📞 "
                "Наши сотрудники свяжутся с тобой и подробно проконсультируют."
            ),
            attachments=_main_menu_attachments(),
        )
        return

    if state == PHONE:
        if not re.fullmatch(r"^\\d+$", text):
            api.send_message(
                user_id=user_id,
                chat_id=chat_id,
                text="Неверный формат! Пожалуйста, введи номер телефона, используя только цифры.🔢",
                attachments=_main_menu_attachments(),
            )
            return

        collected["PHONE"] = text
        try:
            api.send_message(chat_id=HR_CHAT_ID, text=_hr_summary(user_id, collected), text_format="markdown")
            logger.info("Заявка пользователя %s отправлена в HR чат %s", user_id, HR_CHAT_ID)
        except Exception as e:
            logger.error("Ошибка при отправке заявки в HR чат: %s", e)
            api.send_message(
                user_id=user_id,
                chat_id=chat_id,
                text="Произошла ошибка при отправке твоей заявки ❌ Пожалуйста, попробуй позже.⏳",
                attachments=_main_menu_attachments(),
            )
            return

        api.send_message(
            user_id=user_id,
            chat_id=chat_id,
            text=f"Спасибо за ответы, {user_name}! Твоя анкета отправлена в отдел кадров📨 Вскоре с тобой свяжутся.📞",
        )
        user_data.pop(user_id, None)
        return


def _handle_event(api: MaxApi, event: IncomingEvent) -> None:
    if event.user_id is None:
        return

    # Не обрабатываем сообщения из HR чата (аналогично Telegram-версии)
    if event.chat_id == HR_CHAT_ID:
        return

    user_id, chat_id = _get_target_ids(event)

    if event.update_type == "bot_started":
        _start_flow(api, event)
        return

    if event.update_type == "message_callback":
        payload = (event.callback_payload or "").strip()
        if payload == "start_questionnaire":
            _ensure_session(user_id)
            _begin_questionnaire(api, user_id, chat_id)
            return
        if payload == "help":
            _ensure_session(user_id)
            _handle_help(api, user_id, chat_id)
            return
        if payload == "close":
            _ensure_session(user_id)
            _handle_close(api, user_id, chat_id)
            return
        return

    if event.update_type == "message_created":
        if event.text is None:
            return
        _handle_text(api, user_id, chat_id, event.text)
        return


def _send_inactivity_reminders(api: MaxApi) -> None:
    current_time = _now()
    inactive_threshold = timedelta(minutes=REMINDER_INTERVAL_MINUTES)

    for uid in list(user_data.keys()):
        session = user_data.get(uid)
        if not session:
            continue
        state = session.get("state")
        last_activity = session.get("last_activity")
        if not last_activity or state in (WAITING_FOR_START_BUTTON, END):
            continue

        if current_time - last_activity >= inactive_threshold:
            try:
                api.send_message(
                    user_id=uid,
                    text="Привет! Ты не завершил заполнение анкеты. Хочешь продолжить?",
                    attachments=_main_menu_attachments(),
                )
                session["last_activity"] = current_time
            except Exception as e:
                logger.error("Не удалось отправить напоминание пользователю %s: %s", uid, e)


def main() -> None:
    # marker можно хранить на диске, чтобы после рестарта не читать старые события
    marker_path = os.environ.get("MAX_MARKER_PATH") or "max_marker.txt"
    marker: Optional[int] = None
    try:
        if os.path.exists(marker_path):
            with open(marker_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
                if raw:
                    marker = int(raw)
    except Exception as e:
        logger.warning("Не удалось прочитать marker из %s: %s", marker_path, e)

    api = MaxApi(MAX_BOT_TOKEN)
    next_reminder_check = time.monotonic() + 10.0

    logger.info("MAX bot started (long polling). HR_CHAT_ID=%s", HR_CHAT_ID)
    try:
        while True:
            try:
                resp = api.get_updates(
                    marker=marker,
                    timeout_s=30,
                    limit=100,
                    types=["message_created", "message_callback", "bot_started"],
                )
                updates = resp.get("updates") or []
                marker = resp.get("marker")

                # persist marker
                try:
                    if marker is not None:
                        with open(marker_path, "w", encoding="utf-8") as f:
                            f.write(str(marker))
                except Exception as e:
                    logger.warning("Не удалось сохранить marker в %s: %s", marker_path, e)

                if isinstance(updates, list):
                    for u in updates:
                        if isinstance(u, dict):
                            event = _extract_event(u)
                            _handle_event(api, event)
            except httpx.HTTPStatusError as e:
                logger.error("MAX API HTTP error: %s", e)
                time.sleep(2)
            except httpx.RequestError as e:
                logger.error("MAX API request error: %s", e)
                time.sleep(2)
            except Exception as e:
                logger.exception("Unhandled error in polling loop: %s", e)
                time.sleep(2)

            if time.monotonic() >= next_reminder_check:
                _send_inactivity_reminders(api)
                next_reminder_check = time.monotonic() + 10.0
    finally:
        api.close()


if __name__ == "__main__":
    main()

