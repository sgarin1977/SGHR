"""Localized recorded access history in the Platform Telegram administrator panel."""
from datetime import UTC, datetime

from ui.platform_manual_access_form import tr as access_label

LANGUAGES = ("uk", "ru", "en", "pt", "pl", "de", "nl")
LABELS = {
    "title": ("Журнал доступу", "Журнал доступа", "Access history", "Histórico de acesso",
              "Historia dostępu", "Zugangsverlauf", "Toegangsgeschiedenis"),
    "empty": ("Записів поки немає.", "Записей пока нет.", "There are no entries yet.",
              "Ainda não existem registos.", "Brak wpisów.", "Es gibt noch keine Einträge.",
              "Er zijn nog geen vermeldingen."),
    "back": ("До організації", "К организации", "Back to organization", "Voltar à organização",
             "Wróć do organizacji", "Zur Organisation", "Terug naar organisatie"),
    "actor": ("Виконавець", "Исполнитель", "Actor", "Responsável", "Wykonawca",
              "Ausgeführt von", "Uitgevoerd door"),
    "platform_organization_bootstrapped": ("Створено безкоштовний ліміт", "Создан бесплатный лимит",
        "Free quota initialized", "Limite gratuito criado", "Utworzono bezpłatny limit",
        "Kostenloses Kontingent eingerichtet", "Gratis quotum ingesteld"),
    "platform_module_access_granted": ("Доступ видано", "Доступ выдан", "Access granted",
        "Acesso concedido", "Przyznano dostęp", "Zugang erteilt", "Toegang verleend"),
    "platform_module_access_activated": ("Доступ активовано", "Доступ активирован", "Access activated",
        "Acesso ativado", "Aktywowano dostęp", "Zugang aktiviert", "Toegang geactiveerd"),
    "platform_module_access_suspended": ("Доступ призупинено", "Доступ приостановлен", "Access suspended",
        "Acesso suspenso", "Zawieszono dostęp", "Zugang ausgesetzt", "Toegang opgeschort"),
    "platform_module_access_resumed": ("Доступ відновлено", "Доступ возобновлён", "Access resumed",
        "Acesso retomado", "Wznowiono dostęp", "Zugang wiederaufgenommen", "Toegang hervat"),
    "platform_module_access_revoked": ("Доступ відкликано", "Доступ отозван", "Access revoked",
        "Acesso revogado", "Cofnięto dostęp", "Zugang widerrufen", "Toegang ingetrokken"),
    "platform_module_access_extended": ("Строк доступу продовжено", "Срок доступа продлён", "Access period extended",
        "Período de acesso prolongado", "Przedłużono okres dostępu", "Zugangszeitraum verlängert",
        "Toegangsperiode verlengd"),
    "platform_module_access_shortened": ("Строк доступу скорочено", "Срок доступа сокращён", "Access period shortened",
        "Período de acesso encurtado", "Skrócono okres dostępu", "Zugangszeitraum verkürzt",
        "Toegangsperiode verkort"),
    "platform_module_access_grace_period_started": ("Почався пільговий період", "Начался льготный период",
        "Grace period started", "Período de carência iniciado", "Rozpoczął się okres karencji",
        "Kulanzzeitraum begonnen", "Respijtperiode begonnen"),
    "platform_module_access_expired": ("Строк доступу минув", "Срок доступа истёк", "Access expired",
        "O acesso expirou", "Dostęp wygasł", "Zugang abgelaufen", "Toegang verlopen"),
}


def tr(key, language):
    return LABELS[key][LANGUAGES.index(language if language in LANGUAGES else "ru")]


def utc_text(value):
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def recorded_end(value, language):
    if value is None:
        return access_label("no_end", language)
    return utc_text(datetime.fromisoformat(value))


def history_text(organization, items, language):
    sections = [tr("title", language) + "\n" + organization[:350]]
    if not items:
        sections.append(tr("empty", language))
    for item in items:
        lines = [utc_text(item.occurred_at), tr(item.event_type, language)]
        if item.actor_user_id is not None:
            lines.append(f"{tr('actor', language)}: {item.actor_user_id}")
        before, after = item.recorded_before, item.recorded_after
        if "valid_from" in after:
            start = utc_text(datetime.fromisoformat(after["valid_from"]))
            lines.append(f"{access_label('valid_from', language)}: {start}")
        if "valid_until" in after:
            end = recorded_end(after["valid_until"], language)
            if "valid_until" in before:
                end = recorded_end(before["valid_until"], language) + " → " + end
            lines.append(f"{access_label('valid_until', language)}: {end}")
        if after.get("quota_mode") == "UNLIMITED":
            lines.append(access_label("UNLIMITED", language))
        elif after.get("quota_mode") == "LIMITED" and after.get("quota_limit") is not None:
            lines.append(f"{access_label('quota_mode', language)}: {after['quota_limit']}")
        if item.reason:
            reason = " ".join(item.reason.split())
            excerpt = reason[:200] + ("…" if len(reason) > 200 else "")
            lines.append(f"{access_label('reason', language)}: {excerpt}")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
