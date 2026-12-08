"""Navigation from a project menu whose Telegram state has expired."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ui.texts import t


MESSAGES = {
    "uk": "Це меню вже неактуальне. Відкрийте Construction знову або поверніться в головне меню.",
    "ru": "Это меню устарело. Откройте Construction заново или вернитесь в главное меню.",
    "en": "This menu has expired. Reopen Construction or return to the main menu.",
    "pt": "Este menu expirou. Abra novamente o Construction ou volte ao menu principal.",
    "pl": "To menu wygasło. Otwórz ponownie Construction lub wróć do menu głównego.",
    "de": "Dieses Menü ist abgelaufen. Öffnen Sie Construction erneut oder kehren Sie zum Hauptmenü zurück.",
    "nl": "Dit menu is verlopen. Open Construction opnieuw of ga terug naar het hoofdmenu.",
}


async def answer_expired_project_menu(callback):
    language = (callback.from_user.language_code or "ru").lower().split("-", 1)[0]
    await callback.message.answer(
        MESSAGES.get(language, MESSAGES["ru"]),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=t("construction_bot_home_btn", language), callback_data="CS_ORGS",
            )],
            [InlineKeyboardButton(
                text=t("main_menu", language), callback_data="GLOBAL_MAIN_MENU",
            )],
        ]),
    )
