"""Localized display of Platform access and organization estimate usage."""
from datetime import UTC

LANGUAGES = ("uk", "ru", "en", "pt", "pl", "de", "nl")
TEXT = {
    "title": ("Доступ і підписка", "Доступ и подписка", "Access and subscription", "Acesso e subscrição",
              "Dostęp i subskrypcja", "Zugang und Abonnement", "Toegang en abonnement"),
    "free": ("Безкоштовний доступ", "Бесплатный доступ", "Free access", "Acesso gratuito",
             "Bezpłatny dostęp", "Kostenloser Zugang", "Gratis toegang"),
    "active": ("Повний доступ", "Полный доступ", "Full access", "Acesso completo",
               "Pełny dostęp", "Voller Zugang", "Volledige toegang"),
    "grace": ("Пільговий період", "Льготный период", "Grace period", "Período de carência",
              "Okres karencji", "Kulanzzeitraum", "Respijtperiode"),
    "used": ("Використано кошторисів: {used} з {limit}", "Использовано смет: {used} из {limit}",
             "Estimates used: {used} of {limit}", "Orçamentos usados: {used} de {limit}",
             "Wykorzystane kosztorysy: {used} z {limit}", "Verwendete Kostenvoranschläge: {used} von {limit}",
             "Gebruikte begrotingen: {used} van {limit}"),
    "remaining": ("Залишилося: {remaining}", "Осталось: {remaining}", "Remaining: {remaining}",
                  "Restantes: {remaining}", "Pozostało: {remaining}", "Verbleibend: {remaining}",
                  "Resterend: {remaining}"),
    "unlimited": ("Кошториси без обмежень", "Сметы без ограничений", "Unlimited estimates",
                  "Orçamentos ilimitados", "Nielimitowane kosztorysy", "Unbegrenzte Kostenvoranschläge",
                  "Onbeperkt begrotingen"),
    "until": ("Доступ до", "Доступ до", "Access until", "Acesso até", "Dostęp do", "Zugang bis", "Toegang tot"),
    "ended": ("Строк доступу закінчився", "Срок доступа закончился", "Access term ended",
              "O período de acesso terminou", "Okres dostępu minął", "Die Zugangsfrist ist abgelaufen",
              "De toegangsperiode is afgelopen"),
    "FREE_QUOTA_EXHAUSTED": ("Безкоштовний ліміт вичерпано.", "Бесплатный лимит исчерпан.",
                             "The free limit is exhausted.", "O limite gratuito foi atingido.",
                             "Wyczerpano bezpłatny limit.", "Das kostenlose Kontingent ist ausgeschöpft.",
                             "De gratis limiet is bereikt."),
    "NON_FREE_EXPIRED": ("Підписка закінчилася.", "Срок подписки истёк.", "The subscription has expired.",
                         "A subscrição expirou.", "Subskrypcja wygasła.", "Das Abonnement ist abgelaufen.",
                         "Het abonnement is verlopen."),
    "NON_FREE_QUOTA_EXHAUSTED": ("Ліміт підписки вичерпано.", "Лимит подписки исчерпан.",
                                  "The subscription limit is exhausted.", "O limite da subscrição foi atingido.",
                                  "Wyczerpano limit subskrypcji.", "Das Abonnementkontingent ist ausgeschöpft.",
                                  "De abonnementslimiet is bereikt."),
    "MODULE_DISABLED": ("Будівельний модуль вимкнено.", "Строительный модуль отключён.",
                         "The Construction module is disabled.", "O módulo de construção está desativado.",
                         "Moduł budowlany jest wyłączony.", "Das Baumodul ist deaktiviert.",
                         "De bouwmodule is uitgeschakeld."),
    "blocked": ("Наразі немає доступу для нових облікових дій із кошторисами.",
                "Доступ к новым учитываемым операциям со сметами сейчас недоступен.",
                "New billable estimate actions are currently unavailable.",
                "As novas operações contabilizáveis com orçamentos estão indisponíveis.",
                "Nowe operacje wliczane do limitu kosztorysów są niedostępne.",
                "Neue kontingentrelevante Aktionen sind derzeit nicht verfügbar.",
                "Nieuwe begrotingsacties die meetellen voor het limiet zijn momenteel niet beschikbaar."),
    "denied": ("Недостатньо прав для перегляду підписки.", "Недостаточно прав для просмотра подписки.",
               "You do not have permission to view the subscription.",
               "Não tem permissão para ver a subscrição.", "Brak uprawnień do wyświetlenia subskrypcji.",
               "Sie dürfen das Abonnement nicht einsehen.", "Je mag het abonnement niet bekijken."),
}


def tr(key, language):
    lang = language if language in LANGUAGES else "ru"
    return TEXT[key][LANGUAGES.index(lang)]


def overview_text(overview, plan_name, language, *, heading="title"):
    usage = overview.effective_usage
    lines = [tr(heading, language), ""]
    counter = None
    if usage.state == "BLOCKED":
        reason = usage.reason if usage.reason in {
            "FREE_QUOTA_EXHAUSTED", "NON_FREE_EXPIRED", "NON_FREE_QUOTA_EXHAUSTED", "MODULE_DISABLED",
        } else "blocked"
        lines.append(tr(reason, language))
        if reason == "FREE_QUOTA_EXHAUSTED":
            counter = overview.initial_free_usage
    else:
        state = {"FREE": "free", "ACTIVE": "active", "GRACE_PERIOD": "grace"}[usage.state]
        lines.append(tr(state, language))
        if plan_name:
            lines.append(plan_name)
        if usage.valid_until is not None:
            label = tr("ended" if usage.state == "GRACE_PERIOD" else "until", language)
            deadline = usage.valid_until.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC")
            lines.append(f"{label}: {deadline}")
        if usage.quota_mode == "LIMITED":
            counter = usage
        else:
            lines.append(tr("unlimited", language))

    if counter is not None:
        lines.append(tr("used", language).format(used=counter.used, limit=counter.limit))
        lines.append(tr("remaining", language).format(remaining=counter.remaining))
    return "\n".join(lines)


TEXT.update({
    "manage": ("Керування підпискою", "Управление подпиской", "Manage subscription",
               "Gerir subscrição", "Zarządzaj subskrypcją", "Abonnement verwalten", "Abonnement beheren"),
    "renewal": (
        "Щоб продовжити доступ банківським переказом, зверніться до адміністратора платформи.",
        "Чтобы продлить доступ банковским переводом, обратитесь к администратору платформы.",
        "To renew access by bank transfer, contact the platform administrator.",
        "Para renovar o acesso por transferência bancária, contacte o administrador da plataforma.",
        "Aby przedłużyć dostęp przelewem bankowym, skontaktuj się z administratorem platformy.",
        "Wenden Sie sich an die Plattformverwaltung, um den Zugang per Banküberweisung zu verlängern.",
        "Neem contact op met de platformbeheerder om de toegang per bankoverschrijving te verlengen.",
    ),
    "view_plans": ("Переглянути тарифи", "Посмотреть тарифы", "View plans", "Ver planos",
                   "Zobacz plany", "Tarife ansehen", "Abonnementen bekijken"),
    "plans": ("Тарифи", "Тарифы", "Plans", "Planos", "Plany", "Tarife", "Abonnementen"),
    "plans_empty": ("Активних тарифів поки немає.", "Активных тарифов пока нет.",
                    "There are no active plans yet.", "Ainda não existem planos ativos.",
                    "Brak aktywnych planów.", "Es gibt noch keine aktiven Tarife.",
                    "Er zijn nog geen actieve abonnementen."),
    "month": ("за місяць", "за месяц", "per month", "por mês", "za miesiąc", "pro Monat", "per maand"),
    "quarter": ("за квартал", "за квартал", "per quarter", "por trimestre",
                "za kwartał", "pro Quartal", "per kwartaal"),
    "year": ("за рік", "за год", "per year", "por ano", "za rok", "pro Jahr", "per jaar"),
    "one_time": ("одноразово", "разово", "one-time", "pagamento único", "jednorazowo", "einmalig", "eenmalig"),
    "plan_limit": ("Ліміт кошторисів: {count}", "Лимит смет: {count}", "Estimate limit: {count}",
                   "Limite de orçamentos: {count}", "Limit kosztorysów: {count}",
                   "Limit für Kostenvoranschläge: {count}", "Limiet voor begrotingen: {count}"),
})


def plans_text(plans, language):
    sections = [tr("plans", language)]
    if not plans:
        sections.append(tr("plans_empty", language))
    for plan in plans:
        price = f"{plan.price} {plan.currency} · {tr(plan.billing_period, language)}"
        limit = (
            tr("unlimited", language) if plan.quota_mode == "UNLIMITED"
            else tr("plan_limit", language).format(count=plan.quota_limit)
        )
        sections.append("\n".join((" ".join(plan.name.split()), price, limit)))
    return "\n\n".join(sections)
