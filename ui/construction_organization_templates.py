"""Organization template labels; content comes from the localized API."""
from ui.construction_stage2_settings import tr as common_tr

LANGUAGES = ("uk", "ru", "en", "pt", "pl", "de", "nl")
LABELS = {}


def label(key, *values):
    if len(values) != 7:
        raise ValueError("Translation count differs.")
    LABELS[key] = dict(zip(LANGUAGES, values))


label("title", "Шаблони організації", "Шаблоны организации",
      "Organization templates", "Modelos da organização",
      "Szablony organizacji", "Organisationsvorlagen", "Organisatiesjablonen")
label("empty", "Опублікованих шаблонів організації поки немає.",
      "Опубликованных шаблонов организации пока нет.",
      "No published organization templates yet.",
      "Ainda não existem modelos publicados da organização.",
      "Brak opublikowanych szablonów organizacji.",
      "Es gibt noch keine veröffentlichten Organisationsvorlagen.",
      "Er zijn nog geen gepubliceerde organisatiesjablonen.")
label("active", "Увімкнений", "Включён", "Enabled", "Ativo", "Włączony", "Aktiviert", "Ingeschakeld")
label("inactive", "Вимкнений", "Выключен", "Disabled", "Inativo", "Wyłączony", "Deaktiviert", "Uitgeschakeld")
label("version", "Опублікована версія", "Опубликованная версия", "Published version",
      "Versão publicada", "Opublikowana wersja", "Veröffentlichte Version", "Gepubliceerde versie")
label("sections", "Розділів", "Разделов", "Sections", "Secções", "Sekcje", "Abschnitte", "Secties")
label("questions", "Питань", "Вопросов", "Questions", "Perguntas", "Pytania", "Fragen", "Vragen")
label("list", "До списку шаблонів", "К списку шаблонов", "Back to templates",
      "Voltar aos modelos", "Wróć do szablonów", "Zur Vorlagenliste", "Terug naar sjablonen")
label("published_structure", "Переглянути структуру", "Просмотреть структуру",
      "View structure", "Ver estrutura", "Zobacz strukturę", "Struktur anzeigen", "Structuur bekijken")
label("published_card", "До картки версії", "К карточке версии",
      "Back to version", "Voltar à versão", "Wróć do wersji", "Zur Version", "Terug naar versie")
label("refresh_version", "Оновити цю версію", "Обновить эту версию", "Refresh this version",
      "Atualizar esta versão", "Odśwież tę wersję", "Diese Version aktualisieren", "Deze versie vernieuwen")
label("denied", "Перегляд шаблонів недоступний для поточного доступу.",
      "Просмотр шаблонов недоступен при текущем доступе.",
      "Your current access does not allow viewing these templates.",
      "O seu acesso atual não permite consultar estes modelos.",
      "Bieżący dostęp nie pozwala na przeglądanie tych szablonów.",
      "Ihr aktueller Zugriff erlaubt keine Ansicht dieser Vorlagen.",
      "Uw huidige toegang staat het bekijken van deze sjablonen niet toe.")


label("drafts", "Чернетки", "Черновики", "Drafts", "Rascunhos", "Wersje robocze", "Entwürfe", "Concepten")
label("drafts_empty", "Збережених чернеток поки немає.", "Сохранённых черновиков пока нет.",
      "No saved drafts yet.", "Ainda não há rascunhos guardados.",
      "Brak zapisanych wersji roboczych.", "Es gibt noch keine gespeicherten Entwürfe.",
      "Er zijn nog geen opgeslagen concepten.")


label("create_template", "Створити шаблон", "Создать шаблон", "Create template",
      "Criar modelo", "Utwórz szablon", "Vorlage erstellen", "Sjabloon maken")
label("enter_template_title", "Введіть назву шаблону одним рядком (1–120 символів).",
      "Введите название шаблона одной строкой (1–120 символов).",
      "Enter the template name on one line (1–120 characters).",
      "Introduza o nome do modelo numa linha (1–120 caracteres).",
      "Wpisz nazwę szablonu w jednym wierszu (1–120 znaków).",
      "Geben Sie den Vorlagennamen in einer Zeile ein (1–120 Zeichen).",
      "Voer de sjabloonnaam in op één regel (1–120 tekens).")
label("create_template_failed", "Не вдалося створити шаблон. Можна повторити з меню чернеток.",
      "Не удалось создать шаблон. Можно повторить из меню черновиков.",
      "Could not create the template. You can try again from Drafts.",
      "Não foi possível criar o modelo. Pode tentar novamente em Rascunhos.",
      "Nie udało się utworzyć szablonu. Spróbuj ponownie z menu wersji roboczych.",
      "Die Vorlage konnte nicht erstellt werden. Versuchen Sie es erneut über Entwürfe.",
      "De sjabloon kon niet worden gemaakt. Probeer het opnieuw via Concepten.")


def tr(key, language):
    if key not in LABELS:
        return common_tr(key, language)
    code = (language or "ru").lower().split("-", 1)[0]
    return LABELS[key].get(code, LABELS[key]["ru"])

# CON_031_TELEGRAM_SERVER_DRAFT_LIST_V1

# CON_031_TELEGRAM_CREATE_TEMPLATE_V1
