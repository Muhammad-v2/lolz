from __future__ import annotations

import asyncio
import logging
import time

import db
from lolz_client import BoughtAccountData, LolzClient, LolzError
from email_login import try_attach_email
from telethon_actions import (
    AccountPipelineError,
    check_spam_block,
    cleanup_account,
    connect_from_hex_dc,
    create_new_session,
    get_auth_hex_and_dc,
    terminate_other_sessions,
    terminate_this_session,
)

log = logging.getLogger("worker")


class Worker:
    def __init__(self, send_log):
        self.send_log = send_log
        self.lolz = LolzClient()
        self._running = False
        self._skip_items: dict[int, float] = {}
        self._balance_cache: tuple[float, float] | None = None

    async def stop(self):
        self._running = False
        await self.lolz.close()

    def _mark_skip(self, item_id: int, seconds: int = 600):
        self._skip_items[item_id] = time.monotonic() + seconds

    def _is_skipped(self, item_id: int) -> bool:
        now = time.monotonic()
        exp = self._skip_items.get(item_id)
        if exp is None:
            return False
        if now >= exp:
            self._skip_items.pop(item_id, None)
            return False
        return True

    async def _get_cached_balance(self, max_age: float = 45.0) -> float | None:
        now = time.monotonic()
        if self._balance_cache is not None and (now - self._balance_cache[1]) < max_age:
            return self._balance_cache[0]
        try:
            bal = await self.lolz.get_balance()
            self._balance_cache = (bal, now)
            return bal
        except Exception as e:
            log.debug("Не удалось проверить баланс: %s", e)
            return None

    async def sync_sales(self):
        listed = await db.list_listed_purchases(limit=200)
        if not listed:
            return
        sold_cnt = 0
        deleted_cnt = 0
        for p in listed:
            sell_id = p["sell_item_id"] or p["item_id"]
            if not sell_id:
                continue
            state, actual_price = await self.lolz.get_sell_item_state(int(sell_id))
            if state == "sold":
                await db.mark_sold(p["item_id"], sell_price=actual_price)
                sold_cnt += 1
            elif state == "deleted":
                await db.mark_deleted(p["item_id"])
                deleted_cnt += 1
            await asyncio.sleep(0.4)
        if sold_cnt or deleted_cnt:
            await self.send_log(
                f"📊 Автопроверка продаж: продано {sold_cnt} шт., удалено в убыток {deleted_cnt} шт."
            )

    async def run_forever(self):
        self._running = True
        last_sales_sync = 0.0
        while self._running:
            now = time.monotonic()
            if (now - last_sales_sync) >= 3600:
                last_sales_sync = now
                try:
                    await self.sync_sales()
                except Exception as e:
                    log.warning("Ошибка автопроверки продаж: %s", e)
            try:
                if await db.is_enabled():
                    await self._tick()
            except Exception as e:
                log.exception("Ошибка в рабочем цикле")
                await self.send_log(f"⚠️ Ошибка в рабочем цикле: {e}")
            try:
                interval = int(await db.get_setting("search_interval_sec"))
            except Exception:
                interval = 60
            await asyncio.sleep(max(3, interval))

    async def _tick(self):
        settings = await db.get_settings()
        try:
            remaining = int(settings.get("queue_remaining", "0"))
        except (TypeError, ValueError):
            remaining = 0
        if remaining <= 0:
            return

        price_min = float(settings["buy_min_price"])
        price_max = float(settings["buy_max_price"])
        spam = settings["filter_spam"]
        password = settings["filter_password"]
        session_age_value = int(settings["session_age_value"])
        session_age_period = settings["session_age_period"]

        balance = await self._get_cached_balance()
        if balance is not None and balance < price_min:
            await self.send_log(
                f"💸 Недостаточно средств на Lolz ({balance:.2f}₽ < {price_min:.2f}₽). Покупку пропускаю."
            )
            return

        items = await asyncio.wait_for(
            self.lolz.search_telegram_accounts(
                price_min,
                price_max,
                spam=spam,
                password=password,
                session_age_value=session_age_value,
                session_age_period=session_age_period,
            ),
            timeout=25,
        )
        if not items:
            return

        now = time.monotonic()
        self._skip_items = {k: v for k, v in self._skip_items.items() if v > now}

        candidate_ids = [
            int(it.get("item_id") or it.get("itemId") or it.get("id"))
            for it in items[:20]
            if (it.get("item_id") or it.get("itemId") or it.get("id")) is not None
        ]
        known_ids = await db.get_known_item_ids(candidate_ids)

        for item in items[:20]:
            if not self._running or await db.get_queue() <= 0:
                return
            item_id = item.get("item_id") or item.get("itemId") or item.get("id")
            if item_id is None:
                continue
            item_id = int(item_id)
            if self._is_skipped(item_id) or item_id in known_ids:
                continue

            price = float(item.get("price", price_max))
            if balance is not None and balance < price:
                continue

            try:
                await self._buy_and_process(item_id, price, settings)
                known_ids.add(item_id)
                self._balance_cache = None
                if await db.get_queue() > 0:
                    await asyncio.sleep(3)
                    balance = await self._get_cached_balance(max_age=0)
                    continue
                return
            except LolzError as e:
                msg = str(e)
                low = msg.lower()
                if any(m in low for m in ("недостаточно", "insufficient", "401", "unauthorized")):
                    await self.send_log(f"⛔ Ошибка аккаунта Lolz ({msg[:150]}). Останавливаю цикл.")
                    self._balance_cache = None
                    return
                self._mark_skip(item_id, 600)
                if "продан" in low or "sold" in low or "already" in low or "недоступен" in low:
                    await self.send_log(f"ℹ️ Лот #{item_id} уже купили раньше нас, пробую следующий")
                    continue
                if "403" in low or "нет прав" in low or "облачный пароль" in low:
                    await self.send_log(f"⏭ Лот #{item_id} недоступен ({msg[:120]}), пробую следующий")
                    continue
                log.exception("Ошибка обработки лота %s", item_id)
                try:
                    await db.update_purchase_status(item_id, "error", msg)
                except Exception:
                    pass
                await self.send_log(f"❌ Ошибка обработки аккаунта #{item_id}: {msg}")
                continue
            except Exception as e:
                self._mark_skip(item_id, 600)
                log.exception("Ошибка обработки лота %s", item_id)
                err_text = self._describe_pipeline_error(e)
                try:
                    await db.update_purchase_status(item_id, "error", err_text)
                except Exception:
                    pass
                await self.send_log(f"❌ Ошибка обработки аккаунта #{item_id}: {err_text}")
                continue

    @staticmethod
    def _describe_pipeline_error(e: Exception) -> str:
        text = str(e)
        low = text.lower()
        if "not registered" in low or "authkeyunregistered" in low:
            return (
                "мёртвая/невалидная сессия от продавца — аккаунт уже не "
                "авторизован по этим HEX/DC. Пропускаю этот аккаунт."
            )
        if "constructor id" in low or "typenotfound" in low:
            return (
                "повреждённый ответ от Telegram при чтении данных аккаунта "
                "(похоже на нерабочую/битую сессию от продавца, либо устаревшую "
                "библиотеку Telethon). Пропускаю этот аккаунт."
            )
        return text[:500]

    async def _buy_and_process(self, item_id: int, price: float, settings: dict):
        await self.send_log(f"🛒 Покупаю лот #{item_id} за {price}₽...")
        await self.lolz.buy_item(item_id, price)
        await db.queue_consume_one()
        await db.add_spent(price)
        # Фиксируем покупку сразу, чтобы аккаунт не потерялся при сбое get_item_login_data
        await db.add_purchase(item_id, price)

        acc: BoughtAccountData = await self.lolz.get_bought_account(item_id)
        await db.update_purchase_info(
            item_id,
            phone=acc.phone or "",
            country=acc.country,
            country_code=acc.country_code,
            telegram_user_id=acc.telegram_user_id or None,
        )

        await self.send_log(
            f"✅ Куплен аккаунт #{item_id}\n"
            f"Телефон: {acc.phone}\nСтрана: {acc.country}\nКод: {acc.country_code or '—'}\n"
            f"Цена: {price}₽\n"
            f"User ID: {acc.telegram_user_id or '—'}\n"
            f"HEX: {'есть' if acc.hex_key else 'нет'}, DC: {acc.dc_id or 'нет'}"
        )

        if not acc.hex_key or not acc.dc_id:
            await db.update_purchase_status(item_id, "error", "Нет HEX/DC от Lolz")
            raw = str(acc.raw)[:3500]
            await self.send_log(f"❌ #{item_id}: не получены HEX/DC, остановлен.\nСырой ответ:\n{raw}")
            raise AccountPipelineError("Нет HEX/DC от Lolz")

        bought_client = await connect_from_hex_dc(acc.hex_key, int(acc.dc_id))
        new_client = None
        try:
            await self.send_log(f"🔒 #{item_id}: завершаю старые чужие сессии...")
            await terminate_other_sessions(bought_client)
            try:
                await asyncio.wait_for(bought_client.disconnect(), timeout=5)
                await asyncio.wait_for(bought_client.connect(), timeout=15)
            except Exception as e:
                log.warning("Переподключение bought_client после ResetAuthorizations: %s", e)
            await db.update_purchase_status(item_id, "sessions_terminated")

            await self.send_log(f"🆕 #{item_id}: запрашиваю код и создаю новую сессию...")
            session_task = asyncio.create_task(
                create_new_session(
                    bought_client,
                    acc.phone,
                    password=acc.cloud_password,
                    lolz_code_fetcher=lambda: self.lolz.get_login_code(item_id),
                )
            )
            done, pending = await asyncio.wait({session_task}, timeout=120)
            if session_task in pending:
                session_task.cancel()
                await asyncio.wait({session_task}, timeout=5)
                err_msg = "таймаут создания новой сессии (120с) — сокет Telegram завис"
                await db.update_purchase_status(item_id, "error", err_msg)
                await self.send_log(
                    f"❌ #{item_id}: {err_msg}. "
                    f"Купленная сессия НЕ завершена — доступ не потерян."
                )
                raise AccountPipelineError(err_msg)

            try:
                new_client = session_task.result()
            except AccountPipelineError as e:
                await db.update_purchase_status(item_id, "error", str(e))
                await self.send_log(
                    f"❌ #{item_id}: не удалось создать новую сессию ({e}). "
                    f"Купленная сессия НЕ завершена — доступ не потерян."
                )
                raise

            hex_key, dc_id = await get_auth_hex_and_dc(new_client)

            await db.set_purchase_extra(
                item_id,
                hex_key=hex_key,
                dc_id=dc_id,
                buy_url=f"https://lzt.market/{item_id}/",
                telegram_user_id=acc.telegram_user_id,
            )

            try:
                await asyncio.wait_for(bought_client.disconnect(), timeout=5)
            except Exception as e:
                log.warning("Не удалось отключить bought_client перед чисткой: %s", e)

            await self.send_log(f"🧹 #{item_id}: чищу чаты и контакты...")
            cleanup_report = await cleanup_account(new_client)
            await db.update_purchase_status(item_id, "cleaned")
            await self.send_log(
                f"🧹 #{item_id}: удалено {cleanup_report['deleted']}, "
                f"не удалось {cleanup_report['failed']}"
            )

            spam_status = "unknown"
            if str(settings.get("check_spam_block", "0")) == "1":
                spam_status = await check_spam_block(new_client)
                await self.send_log(f"🛡 #{item_id}: спам-блок = {spam_status}")

            try:
                email_ok, email_info = await try_attach_email(new_client)
                if email_ok:
                    await self.send_log(f"📧 #{item_id}: почта изменена на {email_info}")
                else:
                    await self.send_log(f"ℹ️ #{item_id}: почта не изменена ({email_info})")
            except Exception as e:
                await self.send_log(f"⚠️ #{item_id}: ошибка смены почты ({e})")

            sell_price = float(settings["sell_price"])
            title_tpl = settings["title_template"]
            clean_code = (acc.country_code or "?").lstrip("+")
            try:
                title = title_tpl.format(code=clean_code, country=acc.country or "—")
            except Exception:
                title = f"+{clean_code} {acc.country or '—'} | Чистый | Не трогал"

            after_purchase_note = settings["sell_description"]
            buyer_note = settings["sell_buyer_note"]
            information = f"{after_purchase_note}\n{buyer_note}".strip()

            await self.send_log(f"📤 #{item_id}: выставляю на продажу за {sell_price}₽...")
            try:
                sell_result = await self.lolz.list_for_sale(
                    title=title,
                    price=sell_price,
                    description="",
                    information=information,
                    hex_key=hex_key,
                    dc_id=dc_id,
                )
            except LolzError as e:
                await db.update_purchase_status(item_id, "cleaned_not_listed", str(e))
                await db.set_purchase_extra(item_id, spam_status=spam_status)
                await self.send_log(
                    f"⚠️ #{item_id}: аккаунт готов, но выставить не удалось: {e}\n"
                    f"Можно повторить вручную."
                )
                return

            await self.send_log(f"🚪 #{item_id}: завершаю купленную сессию...")
            try:
                await asyncio.wait_for(bought_client.connect(), timeout=15)
                logout_ok, logout_info = await terminate_this_session(bought_client)
                if not logout_ok:
                    await self.send_log(f"⚠️ #{item_id}: не удалось завершить купленную сессию ({logout_info})")
            except Exception as e:
                await self.send_log(f"⚠️ #{item_id}: не удалось завершить купленную сессию ({e})")
            bought_client = None
            await db.update_purchase_status(item_id, "listed")

            sell_item_id = None
            for key in ("item_id", "itemId", "id"):
                val = sell_result.get(key) if isinstance(sell_result, dict) else None
                if val:
                    sell_item_id = int(val)
                    break

            await db.set_purchase_extra(
                item_id,
                sell_item_id=sell_item_id,
                sell_price=sell_price,
                buy_url=f"https://lzt.market/{item_id}/",
                sell_url=f"https://lzt.market/{sell_item_id}/" if sell_item_id else None,
                hex_key=hex_key,
                dc_id=dc_id,
                telegram_user_id=acc.telegram_user_id,
                spam_status=spam_status,
            )
            await self.send_log(
                f"💰 Аккаунт #{item_id} выставлен на продажу за {sell_price}₽:\n{title}"
            )
        finally:
            if new_client is not None:
                try:
                    await asyncio.wait_for(new_client.disconnect(), timeout=5)
                except Exception:
                    pass
            if bought_client is not None:
                try:
                    await asyncio.wait_for(bought_client.disconnect(), timeout=5)
                except Exception:
                    pass
