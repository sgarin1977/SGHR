"""Draft fields and presentation for the Telegram bank-transfer workflow."""
from datetime import UTC, datetime
from decimal import Decimal
import re
from uuid import UUID

from api.telegram_auth import TelegramAuthenticationError
from services.construction.construction_api_client import ConstructionApiClientError
from services.construction.construction_bot_api_entry import construction_bot_api_entry
from services.platform_currency_catalog import require_platform_currency
from services.platform_subscription_admin_bot_api import prepare_bank_transfer, read_bank_transfer_plans
from ui.platform_manual_access_form import LANGUAGES, tr as access_label
from ui.texts import t

FIELDS = ("amount", "currency", "paid_at", "period_start", "period_end", "payment_reference")
TEXT_PHASES = {f"bank_{field}" for field in FIELDS}
DATE_FIELDS = {"paid_at", "period_start", "period_end"}
POLICIES = ("REQUIRE_SUBSCRIPTION", "FALLBACK_FREE_IF_QUOTA_REMAINS")
LABELS = {
    "title": ("Банківський переказ", "Банковский перевод", "Bank transfer",
              "Transferência bancária", "Przelew bankowy", "Banküberweisung", "Bankoverschrijving"),
    "bank_plans": ("Виберіть тариф", "Выберите тариф", "Choose a plan",
                   "Escolha um plano", "Wybierz taryfę", "Tarif auswählen", "Kies een abonnement"),
    "empty": ("Активних тарифів немає.", "Нет активных тарифов.", "There are no active plans.",
              "Não há planos ativos.", "Brak aktywnych taryf.", "Keine aktiven Tarife.", "Geen actieve abonnementen."),
    "plan": ("Тариф", "Тариф", "Plan", "Plano", "Taryfa", "Tarif", "Abonnement"),
    "amount": ("Отримана сума", "Полученная сумма", "Amount received", "Montante recebido",
               "Otrzymana kwota", "Erhaltener Betrag", "Ontvangen bedrag"),
    "currency": ("Валюта оплати (код ISO)", "Валюта оплаты (код ISO)", "Payment currency (ISO code)",
                 "Moeda do pagamento (código ISO)", "Waluta płatności (kod ISO)",
                 "Zahlungswährung (ISO-Code)", "Betaalvaluta (ISO-code)"),
    "paid_at": ("Дата оплати", "Дата оплаты", "Payment date", "Data do pagamento", "Data płatności",
                "Zahlungsdatum", "Betaaldatum"),
    "period_start": ("Початок періоду", "Начало периода", "Period start", "Início do período",
                     "Początek okresu", "Zeitraumbeginn", "Begin van de periode"),
    "period_end": ("Кінець періоду", "Конец периода", "Period end", "Fim do período",
                   "Koniec okresu", "Zeitraumende", "Einde van de periode"),
    "payment_reference": ("Призначення або посилання на платіж", "Назначение или ссылка на платёж",
                          "Payment reference or link", "Referência ou ligação do pagamento",
                          "Tytuł lub link płatności", "Verwendungszweck oder Zahlungslink",
                          "Betalingskenmerk of link"),
    "review": ("Перевірте реквізити платежу", "Проверьте реквизиты платежа", "Review payment details",
               "Reveja os dados do pagamento", "Sprawdź dane płatności", "Zahlungsdaten prüfen",
               "Controleer de betalingsgegevens"),
    "confirm": ("Підтвердити оплату й активувати", "Подтвердить оплату и активировать",
                "Confirm payment and activate", "Confirmar pagamento e ativar",
                "Potwierdź płatność i aktywuj", "Zahlung bestätigen und aktivieren",
                "Bevestig betaling en activeer"),
    "issued": ("Оплату записано, доступ активовано.", "Оплата записана, доступ активирован.",
               "Payment recorded and access activated.", "Pagamento registado e acesso ativado.",
               "Płatność zapisana, dostęp aktywowany.", "Zahlung erfasst und Zugang aktiviert.",
               "Betaling geregistreerd en toegang geactiveerd."),
    "retry_expired": ("Строк повтору минув. Перевірте журнал доступу.", "Срок повтора истёк. Проверьте журнал доступа.",
                      "The retry window has ended. Check the access history.",
                      "O prazo para repetir terminou. Consulte o histórico de acesso.",
                      "Minął czas ponowienia. Sprawdź historię dostępu.",
                      "Die Wiederholungsfrist ist abgelaufen. Prüfen Sie den Zugangsverlauf.",
                      "De herhaaltermijn is verstreken. Controleer de toegangsgeschiedenis."),
}


def tr(key, language):
    return LABELS[key][LANGUAGES.index(language if language in LANGUAGES else "ru")]


async def plan_page(view, *, bot, event_update, cursor=None):
    notice = None
    plans, next_cursor = [], None
    try:
        async with construction_bot_api_entry(bot=bot, event_update=event_update) as entry:
            items, next_cursor = await read_bank_transfer_plans(
                entry, telegram_user_id=view["telegram_user_id"], user_id=UUID(view["user_id"]),
                session_tenant_id=UUID(view["session_tenant_id"]), cursor=cursor,
            )
        plans = [item.model_dump(mode="json") for item in items]
    except ConstructionApiClientError as error:
        if error.status_code in (401, 403):
            notice = "admin_access_denied"
        elif error.status_code == 429:
            notice = "construction_bot_rate_limited"
        else:
            notice = "construction_bot_error"
    except TelegramAuthenticationError:
        notice = "admin_access_denied"
    return {**view, "phase": "bank_plans", "plans": plans, "next_cursor": next_cursor, "notice": notice}


def field_value(view, field, value):
    fields = {**view["fields"], field: value}
    offset = FIELDS.index(field) + 1
    phase = f"bank_{FIELDS[offset]}" if offset < len(FIELDS) else "bank_policy"
    return {**view, "fields": fields, "phase": phase}


def parse_text(view, value):
    field = view["phase"].removeprefix("bank_")
    value = value.strip()
    if field in DATE_FIELDS:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        if field == "period_end" and parsed <= datetime.fromisoformat(view["fields"]["period_start"]):
            raise ValueError("End must follow start.")
        value = parsed.isoformat()
    elif field == "amount":
        value = value.replace(",", ".")
        if len(value) > 64 or re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) is None:
            raise ValueError("A decimal payment amount is required.")
        amount = Decimal(value)
        if not 0 < amount <= Decimal("9999999999.99") or amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Payment amount must fit the currency scale and storage bounds.")
        value = format(amount, ".2f")
    elif field == "currency":
        value = value.upper()
        require_platform_currency(value)
    elif field == "payment_reference":
        if not 1 <= len(value) <= 4000:
            raise ValueError("Payment reference is required.")
    else:
        raise ValueError("Unexpected payment input.")
    return field_value(view, field, value)


def choose(view, action):
    phase = view["phase"]
    if phase == "bank_period_end" and action == "no_end":
        return field_value(view, "period_end", None)
    if len(action) != 1 or action not in "0123456789":
        return None
    index = int(action)
    if phase == "bank_plans" and index < len(view["plans"]):
        plan = view["plans"][index]
        return {**view, "phase": "bank_amount", "plan": {"name": plan["name"], "id": plan["id"]}}
    if phase == "bank_policy" and index < len(POLICIES):
        fields = {**view["fields"], "post_expiry_policy": POLICIES[index]}
        payload = prepare_bank_transfer(UUID(view["target_tenant_id"]), UUID(view["plan"]["id"]), fields)
        return {**view, "phase": "review", "payload": payload}
    return None


def plan_name(plan):
    return " ".join(plan["name"].split())


def summary_lines(view):
    language, body = view["language"], view["payload"]
    lines = [
        f"{tr('plan', language)}: {plan_name(view['plan'])}",
        f"{tr('amount', language)}: {body['amount']} {body['currency']}",
    ]
    for key in ("paid_at", "period_start", "period_end"):
        value = body[key]
        date = (
            datetime.fromisoformat(value).astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
            if value is not None else access_label("no_end", language)
        )
        lines.append(f"{tr(key, language)}: {date}")
    ref = body["payment_reference"]
    lines.append(f"{tr('payment_reference', language)}: {ref[:1600]}" + ("…" if len(ref) > 1600 else ""))
    lines.append(access_label(body["post_expiry_policy"], language))
    return lines


def render(view):
    language, phase = view["language"], view["phase"]
    lines, choices = [tr("title", language), view["name"], ""], []
    notice = view.get("notice")
    if notice:
        lines.append(t(notice, language))
    if phase == "bank_plans":
        if not notice:
            lines.append(tr("bank_plans" if view["plans"] else "empty", language))
            for index, plan in enumerate(view["plans"]):
                caption = f"{plan_name(plan)[:42]} · {plan['price'][:13]} {plan['currency']}"
                choices.append((caption, str(index)))
            if view["next_cursor"]:
                choices.append((t("construction_bot_next_btn", language), "bank_next"))
    elif phase in TEXT_PHASES:
        field = phase.removeprefix("bank_")
        lines.extend((f"{tr('plan', language)}: {plan_name(view['plan'])}", tr(field, language)))
        if field in DATE_FIELDS:
            lines.append(access_label("date_format", language))
        if field == "period_end":
            choices.append((access_label("no_end", language), "no_end"))
    elif phase == "bank_policy":
        lines.append(access_label("post_expiry_policy", language))
        choices.extend((access_label(value, language), str(i)) for i, value in enumerate(POLICIES))
    else:
        lines.append(tr(phase, language) if phase in LABELS else access_label(phase, language))
        if phase in ("review", "retry", "issued") and notice != "admin_access_denied":
            lines.extend(("", *summary_lines(view)))
        if phase == "review":
            choices.append((tr("confirm", language), "confirm"))
        elif phase == "retry":
            choices.append((access_label("retry_button", language), "retry"))
    return "\n".join(lines), choices
