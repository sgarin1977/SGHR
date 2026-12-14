"""Localized section controls and the first question required by the draft contract."""
from ui.construction_template_draft_structure import LANGUAGES, tr as structure_tr


WORDS = {
    "add_section": (
        "Додати розділ", "Добавить раздел", "Add section", "Adicionar secção",
        "Dodaj sekcję", "Abschnitt hinzufügen", "Sectie toevoegen",
    ),
    "pick_phase": (
        "Виберіть технологічний етап для розділу.", "Выберите технологический этап для раздела.",
        "Choose the work phase for the section.", "Escolha a fase dos trabalhos para a secção.",
        "Wybierz etap prac dla sekcji.", "Wählen Sie die Arbeitsphase für den Abschnitt.",
        "Kies de werkfase voor de sectie.",
    ),
    "enter_name": (
        "Введіть назву розділу одним рядком (1–120 символів).",
        "Введите название раздела одной строкой (1–120 символов).",
        "Enter the section name on one line (1–120 characters).",
        "Introduza o nome da secção numa linha (1–120 caracteres).",
        "Wpisz nazwę sekcji w jednym wierszu (1–120 znaków).",
        "Geben Sie den Abschnittsnamen in einer Zeile ein (1–120 Zeichen).",
        "Voer de sectienaam in op één regel (1–120 tekens).",
    ),
    "initial_gate": (
        "Перше обов’язкове питання", "Первый обязательный вопрос", "First required question",
        "Primeira pergunta obrigatória", "Pierwsze obowiązkowe pytanie",
        "Erste Pflichtfrage", "Eerste verplichte vraag",
    ),
    "order_full": (
        "Між сусідніми розділами немає місця. Змініть їхні номери порядку та повторіть.",
        "Между соседними разделами нет места. Измените их номера порядка и повторите.",
        "There is no space between neighboring sections. Change their sort order and try again.",
        "Não há espaço entre as secções vizinhas. Altere a ordem e tente novamente.",
        "Brak miejsca między sąsiednimi sekcjami. Zmień ich kolejność i spróbuj ponownie.",
        "Zwischen den benachbarten Abschnitten ist kein Platz. Ändern Sie ihre Sortiernummern.",
        "Er is geen ruimte tussen de aangrenzende secties. Wijzig hun sorteervolgorde.",
    ),
    "gate_locale_missing": (
        "Для мови цього шаблону немає тексту першого питання.",
        "Для языка этого шаблона нет текста первого вопроса.",
        "The first question has no text in the language of this template.",
        "A primeira pergunta não tem texto no idioma deste modelo.",
        "Brakuje tekstu pierwszego pytania w języku tego szablonu.",
        "Für die Sprache dieser Vorlage fehlt der Text der ersten Frage.",
        "De tekst van de eerste vraag ontbreekt in de taal van deze sjabloon.",
    ),
    "section_added": (
        "Розділ додано.", "Раздел добавлен.", "Section added.", "Secção adicionada.",
        "Dodano sekcję.", "Abschnitt hinzugefügt.", "Sectie toegevoegd.",
    ),
    "open_section": (
        "Відкрити розділ", "Открыть раздел", "Open section", "Abrir secção",
        "Otwórz sekcję", "Abschnitt öffnen", "Sectie openen",
    ),
}


GATE_LABELS = {
    "uk": ("Чи потрібен цей етап?", "Ні", "Так", "Потрібне уточнення"),
    "ru": ("Нужен ли этот этап?", "Нет", "Да", "Нужно уточнение"),
    "en": ("Is this phase needed?", "No", "Yes", "Needs clarification"),
    "pt": ("Esta fase é necessária?", "Não", "Sim", "Requer esclarecimento"),
    "pl": ("Czy ten etap jest potrzebny?", "Nie", "Tak", "Wymaga wyjaśnienia"),
    "de": ("Ist diese Phase erforderlich?", "Nein", "Ja", "Klärung erforderlich"),
    "nl": ("Is deze fase nodig?", "Nee", "Ja", "Verduidelijking nodig"),
    "es": ("¿Es necesaria esta fase?", "No", "Sí", "Requiere aclaración"),
    "fr": ("Cette phase est-elle nécessaire ?", "Non", "Oui", "À préciser"),
    "it": ("Questa fase è necessaria?", "No", "Sì", "Da chiarire"),
}


def tr(key, language):
    if key not in WORDS:
        return structure_tr(key, language)
    code = language.lower().replace("_", "-").split("-", 1)[0]
    return WORDS[key][LANGUAGES.index(code if code in LANGUAGES else "ru")]


def gate_labels(language):
    code = language.lower().replace("_", "-").split("-", 1)[0]
    return GATE_LABELS.get(code)

# CON_032_TELEGRAM_ADD_BASE_SECTION_V1
