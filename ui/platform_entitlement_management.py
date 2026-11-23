"""Current stored Construction entitlements in the Super Admin panel."""
from datetime import UTC

from ui.platform_manual_access_form import tr as access_label

LANGUAGES = ("uk", "ru", "en", "pt", "pl", "de", "nl")
LABELS = {
    "title": ("Права доступу", "Права доступа", "Entitlements", "Direitos de acesso", "Uprawnienia",
              "Zugangsrechte", "Toegangsrechten"),
    "empty": ("Прав доступу поки немає.", "Прав доступа пока нет.", "There are no entitlements yet.",
              "Ainda não existem direitos de acesso.", "Brak uprawnień.", "Es gibt noch keine Zugangsrechte.",
              "Er zijn nog geen toegangsrechten."),
    "status": ("Стан", "Статус", "Status", "Estado", "Stan", "Status", "Status"),
    "free_source": ("Початковий безкоштовний", "Начальный бесплатный", "Initial free access",
                    "Acesso gratuito inicial", "Początkowy bezpłatny", "Kostenloser Erstzugang", "Gratis starttoegang"),
    "PAID_OFFLINE": ("Банківський переказ", "Банковский перевод", "Bank transfer", "Transferência bancária",
                     "Przelew bankowy", "Banküberweisung", "Bankoverschrijving"),
    "PAID_AUTOMATIC": ("Автоматична оплата", "Автоматическая оплата", "Automatic payment",
                       "Pagamento automático", "Płatność automatyczna", "Automatische Zahlung", "Automatische betaling"),
    "FREE": ("Безкоштовний", "Бесплатный", "Free", "Gratuito", "Bezpłatny", "Kostenlos", "Gratis"),
    "ACTIVE": ("Активний", "Активный", "Active", "Ativo", "Aktywny", "Aktiv", "Actief"),
    "GRACE_PERIOD": ("Пільговий період", "Льготный период", "Grace period", "Período de carência",
                     "Okres karencji", "Kulanzzeitraum", "Respijtperiode"),
    "SUSPENDED": ("Призупинений", "Приостановлен", "Suspended", "Suspenso", "Zawieszony",
                  "Ausgesetzt", "Opgeschort"),
    "EXPIRED": ("Строк минув", "Срок истёк", "Expired", "Expirado", "Wygasł", "Abgelaufen", "Verlopen"),
    "CANCELLED": ("Відкликаний", "Отозван", "Revoked", "Revogado", "Cofnięty", "Widerrufen", "Ingetrokken"),
    "suspend": ("Призупинити", "Приостановить", "Suspend", "Suspender", "Zawieś", "Aussetzen", "Opschorten"),
    "resume": ("Відновити", "Возобновить", "Resume", "Retomar", "Wznów", "Wiederaufnehmen", "Hervatten"),
    "revoke": ("Відкликати", "Отозвать", "Revoke", "Revogar", "Cofnij", "Widerrufen", "Intrekken"),
    "period": ("Змінити строк", "Изменить срок", "Change period", "Alterar período",
               "Zmień okres", "Zeitraum ändern", "Periode wijzigen"),
    "new_end": ("Нове завершення", "Новая дата окончания", "New end date", "Nova data de fim",
                "Nowa data końcowa", "Neues Enddatum", "Nieuwe einddatum"),
    "confirm": ("Підтвердити зміну", "Подтвердить изменение", "Confirm change", "Confirmar alteração",
                "Potwierdź zmianę", "Änderung bestätigen", "Wijziging bevestigen"),
    "saved": ("Зміну збережено.", "Изменение сохранено.", "Change saved.", "Alteração guardada.",
              "Zapisano zmianę.", "Änderung gespeichert.", "Wijziging opgeslagen."),
    "unchanged": ("Змін немає.", "Изменений нет.", "No changes.", "Sem alterações.",
                  "Brak zmian.", "Keine Änderungen.", "Geen wijzigingen."),
    "conflict": ("Стан або версія права конфліктують із дією. Відкрийте картку ще раз.",
                 "Состояние или версия права конфликтует с действием. Откройте карточку снова.",
                 "The entitlement state or version conflicts with this action. Reopen the entitlement.",
                 "O estado ou a versão do direito é incompatível com a ação. Volte a abrir o direito.",
                 "Stan lub wersja uprawnienia jest niezgodna z operacją. Otwórz kartę ponownie.",
                 "Status oder Version des Zugangsrechts steht im Konflikt mit der Aktion. Öffnen Sie die Karte erneut.",
                 "De status of versie van het toegangsrecht conflicteert met deze actie. Open de kaart opnieuw."),
    "reason": ("Вкажіть причину зміни.", "Укажите причину изменения.", "Enter the reason for the change.",
               "Indique o motivo da alteração.", "Podaj powód zmiany.", "Geben Sie den Änderungsgrund ein.",
               "Geef de reden voor de wijziging op."),
    "reason_label": ("Причина", "Причина", "Reason", "Motivo", "Powód", "Grund", "Reden"),
    "invalid": ("Зміну відхилено. Відкрийте картку ще раз.", "Изменение отклонено. Откройте карточку снова.",
                "Change rejected. Reopen the entitlement.", "Alteração rejeitada. Volte a abrir o direito.",
                "Odrzucono zmianę. Otwórz kartę ponownie.", "Änderung abgelehnt. Öffnen Sie die Karte erneut.",
                "Wijziging geweigerd. Open de kaart opnieuw."),
    "retry_expired": ("Строк повтору минув. Перевірте журнал доступу.", "Срок повтора истёк. Проверьте журнал доступа.",
                      "The retry window has ended. Check the access history.",
                      "O prazo para repetir terminou. Consulte o histórico de acesso.",
                      "Minął czas na ponowienie. Sprawdź historię dostępu.",
                      "Die Wiederholungsfrist ist abgelaufen. Prüfen Sie den Zugangsverlauf.",
                      "De herhaaltermijn is verstreken. Controleer de toegangsgeschiedenis."),
}


def tr(key, language):
    return LABELS[key][LANGUAGES.index(language if language in LANGUAGES else "ru")]


def source_label(item, language):
    code = "free_source" if item.source_type == "FREE" else item.source_type
    return tr(code, language) if code in LABELS else access_label(code, language)


def caption(item, language):
    date = item.valid_from.astimezone(UTC).strftime("%Y-%m-%d")
    return f"{source_label(item, language)} · {tr(item.status, language)} · {date}"


def card_text(organization, item, language):
    return "\n".join((tr("title", language), organization[:350], "", *detail_lines(item, language)))


def detail_lines(item, language):
    start = item.valid_from.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    end = (
        item.valid_until.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        if item.valid_until is not None else access_label("no_end", language)
    )
    lines = [
        f"{access_label('source_type', language)}: {source_label(item, language)}",
        f"{tr('status', language)}: {tr(item.status, language)}",
        f"{access_label('valid_from', language)}: {start}",
        f"{access_label('valid_until', language)}: {end}",
    ]
    if item.quota_override is not None:
        lines.append(f"{access_label('quota_mode', language)}: {item.quota_override}")
    lines.append(
        f"{access_label('post_expiry_policy', language)}: "
        f"{access_label(item.post_expiry_policy, language)}"
    )
    return lines
