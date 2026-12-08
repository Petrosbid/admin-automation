import asyncio
import base64
import logging
import secrets
import struct
from time import monotonic
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.types import BufferedInputFile, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from core.config_loader import cfg
from services.site_accounts import SITES, credentials

router = Router()
offers = {}
active = set()
answers = {}


async def captcha_png(image):
    # Read the current challenge at its original size. A second HTTP request
    # could replace the challenge in the login session.
    async def capture():
        await image.scroll_into_view_if_needed(timeout=5000)
        while True:
            result = await image.evaluate("""img => {
                const w = img.naturalWidth, h = img.naturalHeight;
                if (!img.complete || w < 40 || h < 16) return null;
                const canvas = document.createElement('canvas');
                canvas.width = w;
                canvas.height = h;
                canvas.getContext('2d').drawImage(img, 0, 0);
                try {
                    return canvas.toDataURL('image/png').split(',')[1];
                } catch (error) {
                    if (error.name !== 'SecurityError') throw error;
                    return 'screenshot';
                }
            }""")
            if result == "screenshot":
                # Cross-origin images may only be accessible as rendered pixels.
                data = await image.screenshot(type="png")
                width, height = struct.unpack_from(">II", data, 16)
                if width >= 40 and height >= 16:
                    return data
            elif result:
                return base64.b64decode(result, validate=True)
            await asyncio.sleep(0.25)

    return await asyncio.wait_for(capture(), timeout=12)


def private_admin(event):
    return event.chat.type == "private" and event.chat.id in (cfg.get("telegram", "admin_ids", []) or [])


async def guest_link(page, site):
    origin, path = SITES[site]
    if urlsplit(page.url)[:2] != urlsplit(origin)[:2]:
        return False
    links = page.locator(f'a[href="{path}"], a[href="{origin}{path}"], a[href="{path.rstrip("/")}/"], a[href="{origin}{path.rstrip("/")}/"]')
    return any([await link.is_visible() for link in await links.all()])


async def notify_guest(bot, page, site):
    if not bot or site not in SITES or site in active:
        return
    if not await guest_link(page, site):
        return
    for admin in cfg.get("telegram", "admin_ids", []) or []:
        key = (admin, site)
        if key in offers and offers[key][1] > monotonic():
            continue
        token = secrets.token_hex(6)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="تأیید ورود", callback_data=f"site_login:{site}:{token}")]])
        await bot.send_message(admin, f"نشست ورود {site} فعال نیست.", reply_markup=keyboard)
        offers[key] = (token, monotonic() + 900)


@router.message(F.reply_to_message, F.text, lambda m: private_admin(m) and
                (m.chat.id, m.reply_to_message.message_id) in answers)
async def answer(message):
    future = answers.get((message.chat.id, message.reply_to_message.message_id))
    if future and not future.done():
        future.set_result(message.text.strip())


@router.callback_query(F.data.startswith("site_login:"))
async def login(cb):
    from services.monitor_service import monitor_service

    _, site, token = cb.data.split(":")
    key = (cb.from_user.id, site)
    offer = offers.get(key)
    if not private_admin(cb.message) or not offer or offer[0] != token or offer[1] < monotonic():
        return await cb.answer("این درخواست معتبر نیست.", show_alert=True)
    if site in active:
        return await cb.answer("ورود در جریان است.")
    active.add(site)
    page = None
    reply_key = None
    try:
        await cb.answer()
        try:
            username, password = credentials(site)
        except Exception:
            await cb.message.answer(f"ابتدا در ویندوز اجرا کنید: python -m services.site_accounts {site}")
            return
        origin, path = SITES[site]
        context = monitor_service._browser_context
        page = await context.new_page()
        await page.goto(origin + '/', wait_until='domcontentloaded')
        if not await guest_link(page, site):
            await cb.message.answer('در صفحه فعلی سایت درخواست ورود دیده نشد.')
            return
        await page.goto(origin + path, wait_until="domcontentloaded")
        if urlsplit(page.url)[:2] != urlsplit(origin)[:2]:
            raise ValueError("unexpected login origin")
        digi = site == "digimovie"
        form = page.locator("form.dashboard_form" if digi else "form.sign-form")
        field = form.locator('[name="secureq_ans"]' if digi else '[name="captcha"]')
        await form.locator('[name="username"]' if digi else '[name="user"]').fill(username)
        await form.locator('[name="password"]').fill(password)
        prompt = "تا سه دقیقه پاسخ را در جواب همین پیام بفرستید."
        if digi:
            question = await form.locator('input[name="secureq_key"] + span').inner_text()
            msg = await cb.message.answer(question + "\n" + prompt, reply_markup=ForceReply())
        else:
            try:
                data = await captcha_png(form.locator('img[alt="captcha"]'))
            except Exception:
                logging.warning("Could not capture login captcha for %s", site, exc_info=True)
                await cb.message.answer("تصویر کپچا دریافت نشد. لطفاً دوباره «تأیید ورود» را بزنید.")
                return
            msg = await cb.message.answer_photo(BufferedInputFile(data, filename="captcha.png"),
                                                caption=prompt, reply_markup=ForceReply())
        reply_key = (msg.chat.id, msg.message_id)
        future = asyncio.get_running_loop().create_future()
        answers[reply_key] = future
        value = await asyncio.wait_for(future, 180)
        if digi and value.isdecimal():
            value = str(int(value))
        if urlsplit(page.url)[:2] != urlsplit(origin)[:2]:
            raise ValueError("unexpected login origin")
        await field.fill(value)
        await form.locator('button[type="submit"]' if digi else 'button.submit').click()
        await form.wait_for(state="hidden", timeout=12000)
        await page.goto(origin + "/", wait_until="domcontentloaded")
        if urlsplit(page.url)[:2] != urlsplit(origin)[:2] or await guest_link(page, site):
            raise ValueError("session unconfirmed")
        await cb.message.answer("ورود انجام شد.")
    except asyncio.TimeoutError:
        await cb.message.answer("مهلت پاسخ تمام شد. برای تلاش دوباره تأیید ورود را بزنید.")
    except Exception:
        logging.warning("Login did not complete for %s", site)
        await cb.message.answer("ورود تأیید نشد. مشخصات حساب را بررسی کنید و دوباره تأیید ورود را بزنید.")
    finally:
        answers.pop(reply_key, None)
        active.discard(site)
        if page:
            await page.close()
