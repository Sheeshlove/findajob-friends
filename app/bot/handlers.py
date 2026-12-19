"""Telegram-бот для нескольких человек: заявка → одобрение Егора → анкета → опросники → profile.md → карточки.

Шаг человека в регистрации хранится в users.step, поэтому после перезапуска бота анкета продолжается с того же места.
Обработчики тонкие; синхронные вызовы (SQLite, ИИ) — через asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
import io
import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton as B,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup,
                           ReplyKeyboardRemove)

from app import profiles, store
from app.bot import cards
from app.context import Ctx
from app.llm.base import LLMError
from app.onboarding import questions as Q
from app.onboarding import tests as T
from app.onboarding.resume_text import UnsupportedFile, extract_text
from app.pipeline import letters
from app.pipeline.matching import match_user

log = logging.getLogger(__name__)
HTML = {"parse_mode": "HTML", "disable_web_page_preview": True}

NEXT_BUTTON, MAYBE_BUTTON, PROFILE_BUTTON, MORE_BUTTON = "▶ Следующая", "🤔 На грани", "👤 Профиль", "⚙️ Ещё"
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=NEXT_BUTTON), KeyboardButton(text=MAYBE_BUTTON)],
              [KeyboardButton(text=PROFILE_BUTTON), KeyboardButton(text=MORE_BUTTON)]],
    resize_keyboard=True, is_persistent=True)
BOT_COMMANDS = [
    BotCommand(command="start", description="Начать / продолжить анкету"),
    BotCommand(command="next", description="Следующая вакансия"),
    BotCommand(command="profile", description="Мой профиль"),
    BotCommand(command="help", description="Как пользоваться"),
]
HELP = (
    "Я ищу вакансии раз в день по твоему профилю и присылаю подходящие карточками.\n\n"
    f"{NEXT_BUTTON} — следующая подходящая вакансия\n"
    f"{MAYBE_BUTTON} — вакансии «на грани» (балл чуть ниже порога)\n"
    f"{PROFILE_BUTTON} — твой profile.md и план поиска, можно поправить словами\n"
    f"{MORE_BUTTON} — пауза, стиль писем, пройти анкету заново, удалить мои данные\n\n"
    "В карточке «✉️ Письмо» — сопроводительное письмо и разбор вакансии. "
    "Откликаешься ты сам(а): бот ничего не отправляет от твоего имени."
)
WELCOME = (
    "Привет! Я бот, который каждый день ищет вакансии под конкретного человека: на hh.ru, SuperJob, "
    "«Работе России», в Telegram-каналах и на карьерных сайтах (Эйч, Careerspace, The Blueprint и другие).\n\n"
    "Сначала анкета (17 вопросов, ~15 минут) и 4 коротких опросника (~10 минут): интересы, Big Five, "
    "якоря карьеры и тип личности. Из ответов ИИ соберёт твой профиль — по нему я оцениваю вакансии и пишу "
    "сопроводительные. Чем подробнее ответишь, тем точнее подбор.\n\n"
    "Что я храню: твои ответы и профиль на сервере. Их видишь ты и владелец бота; удалить всё можно "
    "в ⚙️ Ещё → «Удалить мои данные». Откликаешься ты сам(а): бот ничего не отправляет от твоего имени."
)


class Service:
    """Состояние бота: контекст, объект Bot, id владельца."""

    def __init__(self, ctx: Ctx, bot: Bot):
        self.ctx, self.bot = ctx, bot
        self.owner = ctx.secrets.owner_chat_id
        self._building: set[int] = set()

    async def db(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    async def send(self, chat_id: int, text: str, **kw):
        try:
            return await self.bot.send_message(chat_id, text, **{**HTML, **kw})
        except Exception as exc:  # человек заблокировал бота и т. п.
            log.warning("Не отправилось в %s: %s", chat_id, exc)
            return None

    # --- регистрация: следующий шаг ---

    async def ask_next(self, chat_id: int) -> None:
        ans = await self.db(store.answers, self.ctx.conn, chat_id)
        q = Q.next_question({k[2:] for k in ans if k.startswith("q:")})
        if q is not None:
            await self.ask_question(chat_id, q, ans)
            return
        for t in T.TESTS:
            if T.next_item(t, ans) is not None:
                if T.next_item(t, ans) == 0:
                    await self.test_intro(chat_id, t)
                else:
                    await self.ask_item(chat_id, t, T.next_item(t, ans))
                return
        await self.build_profile(chat_id)

    async def ask_question(self, chat_id: int, q: Q.Question, ans: dict) -> None:
        await self.db(store.update_user, self.ctx.conn, chat_id, step=f"q:{q.id}")
        n = [x.id for x in Q.QUESTIONS].index(q.id) + 1
        text = f"<b>Вопрос {n} из {len(Q.QUESTIONS)}</b>\n{escape(q.text)}"
        if q.hint:
            text += f"\n<i>{escape(q.hint)}</i>"
        rows = [[B(text=o, callback_data=f"qa:{q.id}:{i}")] for i, o in enumerate(q.options)]
        if not q.required:
            rows.append([B(text="Пропустить", callback_data=f"qs:{q.id}")])
        await self.send(chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)

    async def test_intro(self, chat_id: int, t: T.Test) -> None:
        await self.db(store.update_user, self.ctx.conn, chat_id, step=f"ti:{t.id}")
        n = [x.id for x in T.TESTS].index(t.id) + 1
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [B(text="▶ Пройти", callback_data=f"tg:{t.id}")],
            [B(text="📝 Уже проходил(а) — пришлю результаты", callback_data=f"tt:{t.id}")],
            [B(text="Пропустить", callback_data=f"tx:{t.id}")]])
        await self.send(chat_id, f"<b>Опросник {n} из {len(T.TESTS)}: {escape(t.title)}</b>\n{escape(t.intro)}",
                        reply_markup=kb)

    async def ask_item(self, chat_id: int, t: T.Test, n: int, edit: Message | None = None) -> None:
        await self.db(store.update_user, self.ctx.conn, chat_id, step=f"t:{t.id}:{n}")
        it = t.items[n]
        if it.options:
            rows = [[B(text=it.options[0], callback_data=f"ta:{t.id}:{n}:0")],
                    [B(text=it.options[1], callback_data=f"ta:{t.id}:{n}:1")]]
        else:
            rows = [[B(text=str(v), callback_data=f"ta:{t.id}:{n}:{v}") for v in range(1, 6)]]
        if n > 0:
            rows.append([B(text="↩ Назад", callback_data=f"tb:{t.id}:{n}")])
        text = f"{escape(t.title)} · {n + 1}/{len(t.items)}\n\n<b>{escape(it.text)}</b>"
        if not it.options:
            text += "\n<i>1 — совсем нет, 5 — точно да</i>"
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        if edit is not None:
            try:
                await edit.edit_text(text, reply_markup=kb, **HTML)
                return
            except Exception:
                pass
        await self.send(chat_id, text, reply_markup=kb)

    async def build_profile(self, chat_id: int) -> None:
        if chat_id in self._building:
            return
        self._building.add(chat_id)
        await self.db(store.update_user, self.ctx.conn, chat_id, step="building")
        await self.send(chat_id, "Собираю твой профиль, это займёт минуту-две…")
        try:
            out = await self.db(profiles.build, self.ctx, chat_id)
        except LLMError as exc:
            log.error("Профиль %s не собрался: %s", chat_id, exc)
            await self.db(store.update_user, self.ctx.conn, chat_id, step="build_failed")
            await self.send(chat_id, "ИИ сейчас не ответил. Нажми /start через несколько минут — продолжу "
                                     "с этого места, ответы сохранены.")
            return
        finally:
            self._building.discard(chat_id)
        await self.show_review(chat_id, out.gaps)

    async def show_review(self, chat_id: int, gaps: list[str] | None = None) -> None:
        await self.db(store.update_user, self.ctx.conn, chat_id, step="review")
        await self.send_profile(chat_id)
        text = "Проверь профиль (файл выше) и план поиска. Если что-то не так — напиши словами, поправлю."
        if gaps:
            text += "\n\n<b>Чего не хватает для сильных писем:</b>\n" + "\n".join(f"• {escape(g)}" for g in gaps)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [B(text="✅ Всё верно, начинаем", callback_data="pv:ok")],
            [B(text="✏️ Поправить", callback_data="pv:edit")]])
        await self.send(chat_id, text, reply_markup=kb)

    async def send_profile(self, chat_id: int) -> None:
        text = await self.db(profiles.load_profile, self.ctx, chat_id)
        row = await self.db(store.get_user, self.ctx.conn, chat_id)
        plan = profiles.load_plan(row)
        if text:
            await self.bot.send_document(chat_id, BufferedInputFile(text.encode("utf-8"), "profile.md"),
                                         caption="Твой profile.md")
        if plan is not None:
            await self.send(chat_id, "<b>План поиска</b>\n" + escape(profiles.plan_text(plan, self.ctx.catalog)))

    # --- карточки ---

    async def send_cards(self, chat_id: int, limit: int, *, maybe: bool = False) -> int:
        sc = self.ctx.cfg.scoring
        lo, hi = (sc.maybe_from, sc.threshold) if maybe else (sc.threshold, 101)
        rows = await self.db(store.unsent_matches, self.ctx.conn, chat_id, lo, limit, hi)
        for m in rows:
            msg = await self.send(chat_id, cards.card_text(m), reply_markup=cards.card_keyboard(m))
            if msg is not None:
                await self.db(store.mark_sent, self.ctx.conn, m["id"])
        return len(rows)

    async def deliver_daily(self, chat_id: int) -> None:
        left = self.ctx.cfg.scoring.max_cards_per_day
        sent = await self.send_cards(chat_id, left)
        sc = self.ctx.cfg.scoring
        more = len(await self.db(store.unsent_matches, self.ctx.conn, chat_id, sc.threshold, 200))
        maybe = len(await self.db(store.unsent_matches, self.ctx.conn, chat_id, sc.maybe_from, 200, sc.threshold))
        if sent == 0:
            text = "Сегодня подходящих вакансий не нашлось."
        else:
            text = f"Это {sent} лучших за сегодня."
        if more:
            text += f" Ещё {more} — по кнопке {NEXT_BUTTON}."
        if maybe:
            text += f" На грани: {maybe} ({MAYBE_BUTTON})."
        await self.send(chat_id, text, reply_markup=MAIN_KEYBOARD)

    async def match_now(self, chat_id: int) -> None:
        """Подбор по уже собранному пулу (без нового сбора) — сразу после регистрации."""
        row = await self.db(store.get_user, self.ctx.conn, chat_id)
        plan = profiles.load_plan(row)
        profile = await self.db(profiles.load_profile, self.ctx, chat_id)
        if plan is None or not profile:
            return
        self.ctx.llm.reset_run()
        await self.db(match_user, self.ctx, chat_id, plan, profile)
        await self.deliver_daily(chat_id)


def build_router(svc: Service) -> Router:
    r = Router()
    ctx = svc.ctx

    async def user_of(chat_id: int):
        return await svc.db(store.get_user, ctx.conn, chat_id)

    def is_owner(chat_id: int) -> bool:
        return svc.owner is not None and chat_id == svc.owner

    # --- /start и заявка ---

    @r.message(CommandStart())
    async def start(m: Message):
        cid = m.chat.id
        u = await user_of(cid)
        if u is None or u["status"] == "deleted":
            limit_hit = await svc.db(store.count_users, ctx.conn) >= ctx.cfg.access.max_users
            auto = is_owner(cid) or ctx.cfg.access.mode == "open"
            if limit_hit and not is_owner(cid):
                await svc.send(cid, "Сейчас мест нет: бот рассчитан на небольшой круг друзей.")
                return
            if u is None:
                await svc.db(store.create_user, ctx.conn, cid, username=m.from_user.username,
                             name=m.from_user.full_name, status="approved" if auto else "pending")
            else:
                await svc.db(store.update_user, ctx.conn, cid, status="approved" if auto else "pending",
                             username=m.from_user.username, name=m.from_user.full_name)
            await svc.send(cid, WELCOME, reply_markup=ReplyKeyboardRemove())
            if not auto:
                await svc.send(cid, "Я отправил заявку владельцу бота. Как только он одобрит — начнём анкету.")
                if svc.owner:
                    who = escape(m.from_user.full_name or "")
                    if m.from_user.username:
                        who += f" (@{escape(m.from_user.username)})"
                    kb = InlineKeyboardMarkup(inline_keyboard=[[
                        B(text="✅ Пустить", callback_data=f"adm:ok:{cid}"),
                        B(text="⛔ Отказать", callback_data=f"adm:no:{cid}")]])
                    await svc.send(svc.owner, f"Новая заявка: {who}", reply_markup=kb)
                return
            await svc.ask_next(cid)
            return
        if u["status"] == "pending":
            await svc.send(cid, "Заявка ещё ждёт одобрения владельца бота.")
        elif u["status"] == "rejected":
            await svc.send(cid, "Владелец бота пока не открыл тебе доступ.")
        elif u["status"] in ("active", "paused"):
            await svc.send(cid, HELP, reply_markup=MAIN_KEYBOARD)
        elif u["step"] == "review":
            await svc.show_review(cid)
        else:
            await svc.ask_next(cid)

    @r.callback_query(F.data.startswith("adm:"))
    async def admin_decision(c: CallbackQuery):
        if not is_owner(c.from_user.id):
            await c.answer()
            return
        _, verdict, raw = c.data.split(":")
        cid = int(raw)
        if verdict == "ok":
            await svc.db(store.update_user, ctx.conn, cid, status="approved")
            await c.message.edit_text(c.message.text + " — пущен(а) ✅")
            await svc.send(cid, "Доступ открыт, начинаем!")
            await svc.ask_next(cid)
        else:
            await svc.db(store.update_user, ctx.conn, cid, status="rejected")
            await c.message.edit_text(c.message.text + " — отказано")
        await c.answer()

    # --- анкета ---

    @r.callback_query(F.data.startswith("qa:") | F.data.startswith("qs:"))
    async def question_button(c: CallbackQuery):
        cid = c.message.chat.id
        kind, qid, *rest = c.data.split(":")
        q = Q.BY_ID.get(qid)
        u = await user_of(cid)
        if q is None or u is None or u["step"] != f"q:{qid}":
            await c.answer("Этот вопрос уже позади")
            return
        value = q.options[int(rest[0])] if kind == "qa" else "(пропущено)"
        await svc.db(store.set_answer, ctx.conn, cid, f"q:{qid}", value)
        await c.message.edit_reply_markup(reply_markup=None)
        await c.answer(value[:60])
        await svc.ask_next(cid)

    # --- опросники ---

    @r.callback_query(F.data.startswith(("tg:", "tt:", "tx:")))
    async def test_choice(c: CallbackQuery):
        cid = c.message.chat.id
        kind, tid = c.data.split(":")
        t = T.BY_ID[tid]
        await c.message.edit_reply_markup(reply_markup=None)
        await c.answer()
        if kind == "tg":
            await svc.ask_item(cid, t, 0)
        elif kind == "tt":
            await svc.db(store.update_user, ctx.conn, cid, step=f"tt:{tid}")
            await svc.send(cid, f"Пришли результаты «{escape(t.title)}» одним сообщением: шкалы и баллы, "
                                "как в отчёте теста.")
        else:
            await svc.db(store.set_answer, ctx.conn, cid, T.skipped_key(t), "1")
            await svc.ask_next(cid)

    @r.callback_query(F.data.startswith(("ta:", "tb:")))
    async def test_answer(c: CallbackQuery):
        cid = c.message.chat.id
        parts = c.data.split(":")
        t, n = T.BY_ID[parts[1]], int(parts[2])
        if parts[0] == "tb":  # назад: стираем прошлый ответ и показываем пункт снова
            await svc.db(store.clear_answers, ctx.conn, cid, T.key(t, n - 1))
            await svc.ask_item(cid, t, n - 1, edit=c.message)
            await c.answer()
            return
        await svc.db(store.set_answer, ctx.conn, cid, T.key(t, n), parts[3])
        await c.answer()
        ans = await svc.db(store.answers, ctx.conn, cid)
        nxt = T.next_item(t, ans)
        if nxt is not None:
            await svc.ask_item(cid, t, nxt, edit=c.message)
            return
        summary = T.summary(t, ans)
        try:
            await c.message.edit_text(f"Готово. {escape(summary or '')}", **HTML)
        except Exception:
            pass
        await svc.ask_next(cid)

    # --- проверка профиля ---

    @r.callback_query(F.data.startswith("pv:"))
    async def profile_review(c: CallbackQuery):
        cid = c.message.chat.id
        await c.answer()
        await c.message.edit_reply_markup(reply_markup=None)
        if c.data == "pv:ok":
            ans = await svc.db(store.answers, ctx.conn, cid)
            style = letters.style_from_answer(ans.get("q:letter_style"))
            await svc.db(store.update_user, ctx.conn, cid, status="active", step="done", letter_style=style)
            hour = f"{ctx.cfg.schedule.daily_hour:02d}:{ctx.cfg.schedule.daily_minute:02d}"
            await svc.send(cid, f"Готово! Каждый день в {hour} (по Москве) я ищу новые вакансии и присылаю "
                                "лучшие. А сейчас посмотрю, что уже есть в базе…", reply_markup=MAIN_KEYBOARD)
            if svc.owner and cid != svc.owner:
                u = await user_of(cid)
                await svc.send(svc.owner, f"{escape(u['name'] or str(cid))} закончил(а) регистрацию.")
            await svc.match_now(cid)
        else:
            await svc.db(store.update_user, ctx.conn, cid, step="revise")
            await svc.send(cid, "Напиши, что поправить: добавить факт, убрать роль, поменять город, "
                                "подтвердить факт с ⚠ и т. п.")

    # --- меню активного пользователя ---

    @r.message(Command("next"))
    @r.message(F.text == NEXT_BUTTON)
    async def next_card(m: Message):
        if not await active_or_hint(m):
            return
        if not await svc.send_cards(m.chat.id, 1):
            await svc.send(m.chat.id, "Новых подходящих нет. Следующий поиск — завтра утром.")

    @r.message(F.text == MAYBE_BUTTON)
    async def maybe_cards(m: Message):
        if not await active_or_hint(m):
            return
        if not await svc.send_cards(m.chat.id, 3, maybe=True):
            await svc.send(m.chat.id, "Вакансий «на грани» нет.")

    @r.message(Command("profile"))
    @r.message(F.text == PROFILE_BUTTON)
    async def show_profile(m: Message):
        if not await active_or_hint(m):
            return
        await svc.send_profile(m.chat.id)
        kb = InlineKeyboardMarkup(inline_keyboard=[[B(text="✏️ Поправить", callback_data="mx:edit")]])
        await svc.send(m.chat.id, "Чтобы поправить профиль или план поиска — нажми и напиши словами.",
                       reply_markup=kb)

    @r.message(Command("help"))
    async def help_(m: Message):
        await svc.send(m.chat.id, HELP)

    @r.message(F.text == MORE_BUTTON)
    async def more(m: Message):
        u = await active_or_hint(m)
        if not u:
            return
        paused = u["status"] == "paused"
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [B(text="▶ Возобновить поиск" if paused else "⏸ Пауза поиска", callback_data="mx:pause")],
            [B(text="✍️ Стиль писем", callback_data="mx:style"), B(text="📊 За неделю", callback_data="mx:stats")],
            [B(text="🔁 Пройти анкету заново", callback_data="mx:redo")],
            [B(text="🗑 Удалить мои данные", callback_data="mx:delete")]])
        await svc.send(m.chat.id, "Что сделать?", reply_markup=kb)

    async def active_or_hint(m: Message):
        u = await user_of(m.chat.id)
        if u is None or u["status"] not in ("active", "paused"):
            await svc.send(m.chat.id, "Сначала регистрация: нажми /start.")
            return None
        return u

    @r.callback_query(F.data.startswith("mx:"))
    async def more_action(c: CallbackQuery):
        cid = c.message.chat.id
        act = c.data.split(":")[1]
        u = await user_of(cid)
        await c.answer()
        if u is None:
            return
        if act == "pause":
            new = "active" if u["status"] == "paused" else "paused"
            await svc.db(store.update_user, ctx.conn, cid, status=new)
            await svc.send(cid, "Поиск возобновлён." if new == "active" else "Поиск на паузе. Вернуть — там же.")
        elif act == "style":
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                B(text=v.capitalize(), callback_data=f"st:{k}") for k, v in letters.STYLES.items()]])
            await svc.send(cid, f"Сейчас: {letters.STYLES.get(u['letter_style'], u['letter_style'])}. Какой стиль?",
                           reply_markup=kb)
        elif act == "stats":
            s = await svc.db(store.user_stats, ctx.conn, cid)
            await svc.send(cid, f"За 7 дней: просмотрено {s['seen']}, оценено ИИ {s['scored']}, "
                                f"карточек {s['sent']}, откликов {s['applied']}, пропущено {s['skipped']}.")
        elif act == "edit":
            await svc.db(store.update_user, ctx.conn, cid, step="revise")
            await svc.send(cid, "Напиши, что поправить в профиле или плане поиска.")
        elif act == "redo":
            kb = InlineKeyboardMarkup(inline_keyboard=[[B(text="Да, заново", callback_data="mx:redo_yes"),
                                                        B(text="Отмена", callback_data="mx:no")]])
            await svc.send(cid, "Ответы анкеты и опросников сотрутся, профиль соберётся заново. Точно?",
                           reply_markup=kb)
        elif act == "redo_yes":
            await svc.db(store.clear_answers, ctx.conn, cid, "")
            await svc.db(store.update_user, ctx.conn, cid, status="approved", step=None)
            await svc.send(cid, "Начинаем заново.", reply_markup=ReplyKeyboardRemove())
            await svc.ask_next(cid)
        elif act == "delete":
            kb = InlineKeyboardMarkup(inline_keyboard=[[B(text="Да, удалить всё", callback_data="mx:delete_yes"),
                                                        B(text="Отмена", callback_data="mx:no")]])
            await svc.send(cid, "Удалю анкету, профиль, оценки и письма. Это необратимо. Точно?", reply_markup=kb)
        elif act == "delete_yes":
            await svc.db(store.delete_user_data, ctx.conn, cid)
            await svc.db(profiles.delete_files, ctx, cid)
            await svc.send(cid, "Удалил. Если захочешь вернуться — /start.", reply_markup=ReplyKeyboardRemove())
        else:
            await c.message.edit_reply_markup(reply_markup=None)

    @r.callback_query(F.data.startswith("st:"))
    async def set_style(c: CallbackQuery):
        style = c.data.split(":")[1]
        await svc.db(store.update_user, ctx.conn, c.message.chat.id, letter_style=style)
        await c.answer(f"Стиль: {letters.STYLES.get(style)}")
        await c.message.edit_reply_markup(reply_markup=None)

    # --- карточки: решения и письма ---

    async def own_match(c: CallbackQuery, mid: int):
        m = await svc.db(store.get_match, ctx.conn, mid)
        if m is None or m["chat_id"] != c.message.chat.id:
            await c.answer("Карточка не найдена")
            return None
        return m

    @r.callback_query(F.data.startswith("d:"))
    async def decide(c: CallbackQuery):
        _, raw, decision = c.data.split(":")
        m = await own_match(c, int(raw))
        if m is None:
            return
        await svc.db(store.decide, ctx.conn, m["id"], decision)
        label = {"applied": "✅ Откликнулся", "skipped": "❌ Не то", "later": "⏰ Позже"}[decision]
        await c.answer(label)
        try:
            await c.message.edit_text(c.message.html_text + f"\n\n<b>{label}</b>", **HTML)
        except Exception:
            pass

    @r.callback_query(F.data.startswith("l:"))
    async def letter(c: CallbackQuery):
        _, raw, style = c.data.split(":")
        m = await own_match(c, int(raw))
        if m is None:
            return
        await c.answer("Пишу письмо…")
        await write_and_send(c.message.chat.id, m, style if style != "0" else None, None)

    @r.callback_query(F.data.startswith("lc:"))
    async def letter_comment(c: CallbackQuery):
        m = await own_match(c, int(c.data.split(":")[1]))
        if m is None:
            return
        await svc.db(store.update_user, ctx.conn, c.message.chat.id, step=f"lc:{m['id']}")
        await c.answer()
        await svc.send(c.message.chat.id, "Напиши, что изменить в письме.")

    async def write_and_send(cid: int, m, style: str | None, comment: str | None):
        u = await user_of(cid)
        profile = await svc.db(profiles.load_profile, ctx, cid)
        try:
            out = await svc.db(letters.write_letter, ctx, cid, m, profile,
                               style=style or u["letter_style"], comment=comment)
        except LLMError as exc:
            await svc.send(cid, f"Письмо не получилось: {escape(str(exc)[:200])}")
            return
        await svc.send(cid, cards.letter_text(out), reply_markup=cards.letter_keyboard(m["id"]))

    # --- документы (резюме в анкете) ---

    @r.message(F.document)
    async def document(m: Message):
        cid = m.chat.id
        u = await user_of(cid)
        if u is None or u["step"] != "q:experience":
            await svc.send(cid, "Файл сейчас не нужен. Резюме можно прислать на вопросе про опыт.")
            return
        if (m.document.file_size or 0) > 5_000_000:
            await svc.send(cid, "Файл больше 5 МБ — пришли поменьше или вставь текст.")
            return
        buf = io.BytesIO()
        await svc.bot.download(m.document, destination=buf)
        try:
            text = await svc.db(extract_text, m.document.file_name or "", buf.getvalue())
        except UnsupportedFile as exc:
            await svc.send(cid, escape(str(exc)))
            return
        except Exception as exc:
            await svc.send(cid, f"Не смог прочитать файл ({type(exc).__name__}). Вставь текст сообщением.")
            return
        cap = (m.caption or "").strip()
        await svc.db(store.set_answer, ctx.conn, cid, "q:experience",
                     (f"{cap}\n\n" if cap else "") + f"Резюме из файла:\n{text}")
        await svc.send(cid, f"Резюме прочитал ({len(text)} знаков).")
        await svc.ask_next(cid)

    # --- свободный текст: ответ на текущий шаг ---

    @r.message(F.text)
    async def text(m: Message):
        cid = m.chat.id
        u = await user_of(cid)
        if u is None:
            await svc.send(cid, "Нажми /start, чтобы начать.")
            return
        step = u["step"] or ""
        body = (m.text or "").strip()
        if step.startswith("q:"):
            await svc.db(store.set_answer, ctx.conn, cid, step, body[:6000])
            await svc.ask_next(cid)
        elif step.startswith("tt:"):
            t = T.BY_ID[step[3:]]
            await svc.db(store.set_answer, ctx.conn, cid, T.text_key(t), body[:3000])
            await svc.ask_next(cid)
        elif step.startswith("t:") or step.startswith("ti:"):
            await svc.send(cid, "Здесь ответ кнопками под вопросом выше 👆")
        elif step == "revise":
            await svc.send(cid, "Правлю профиль…")
            try:
                out = await svc.db(profiles.revise, ctx, cid, body)
            except LLMError as exc:
                await svc.send(cid, f"Не получилось: {escape(str(exc)[:200])}. Попробуй ещё раз.")
                return
            if u["status"] in ("active", "paused"):
                await svc.db(store.update_user, ctx.conn, cid, step="done")
                await svc.send_profile(cid)
                await svc.send(cid, "Готово, профиль обновлён. Новый план — со следующего поиска.")
            else:
                await svc.show_review(cid, out.gaps)
        elif step.startswith("lc:"):
            await svc.db(store.update_user, ctx.conn, cid, step="done")
            mm = await svc.db(store.get_match, ctx.conn, int(step[3:]))
            if mm is not None and mm["chat_id"] == cid:
                await svc.send(cid, "Переписываю…")
                await write_and_send(cid, mm, None, body[:1000])
        elif step == "build_failed":
            await svc.build_profile(cid)
        elif u["status"] in ("active", "paused"):
            await svc.send(cid, HELP, reply_markup=MAIN_KEYBOARD)
        else:
            await svc.send(cid, "Нажми /start, чтобы продолжить.")

    return r


def build_owner_router(svc: Service, runner) -> Router:
    """Команды владельца: люди, ручной запуск сбора, источники."""
    r = Router()
    owner = svc.owner

    @r.message(Command("users"), F.chat.id == owner)
    async def users(m: Message):
        rows = await svc.db(store.users_by_status, svc.ctx.conn, "pending", "approved", "active", "paused", "rejected")
        if not rows:
            await svc.send(owner, "Пока никого.")
            return
        lines = [f"• {escape(u['name'] or '')} {('@' + escape(u['username'])) if u['username'] else ''} — "
                 f"{u['status']}{', шаг ' + escape(u['step']) if u['step'] and u['status'] != 'active' else ''}"
                 for u in rows]
        await svc.send(owner, "Пользователи:\n" + "\n".join(lines))

    @r.message(Command("run"), F.chat.id == owner)
    async def run(m: Message):
        if not await runner.start():
            await svc.send(owner, "Сбор уже идёт.")
            return
        await svc.send(owner, "Запустил сбор и подбор для всех. Это долго (паузы 10 с к hh, 4 с к сайтам) — "
                              "пришлю отчёт.")

    @r.message(Command("sources"), F.chat.id == owner)
    async def sources(m: Message):
        import json as _json
        bad_tg = _json.loads(await svc.db(store.kv_get, svc.ctx.conn, "tg_channels_failed") or "{}")
        bad_pages = _json.loads(await svc.db(store.kv_get, svc.ctx.conn, "career_pages_failed") or "{}")
        lines = [f"Каналы не читаются: {len(bad_tg)}"] + [f"• @{escape(k)}: {escape(v[:80])}" for k, v in
                                                          list(bad_tg.items())[:40]]
        lines += [f"Страницы с ошибкой: {len(bad_pages)}"] + [f"• {escape(k)}: {escape(v[:80])}" for k, v in
                                                            bad_pages.items()]
        await svc.send(owner, "\n".join(lines))

    return r
