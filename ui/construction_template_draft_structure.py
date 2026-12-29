"""Editor controls are localized; original authoring text stays explicit."""
from ui.construction_template_draft_header import tr as common_tr

LANGUAGES = ("uk", "ru", "en", "pt", "pl", "de", "nl")
LABELS = {}


def label(key, *values):
    if len(values) != 7:
        raise ValueError("Translation count differs.")
    LABELS[key] = dict(zip(LANGUAGES, values))


label("structure", "Структура оригіналу", "Структура оригинала", "Original structure",
      "Estrutura original", "Struktura oryginału", "Originalstruktur", "Oorspronkelijke structuur")
label("sections_title", "Розділи чернетки", "Разделы черновика", "Draft sections",
      "Secções do rascunho", "Sekcje wersji roboczej", "Entwurfsabschnitte", "Conceptsecties")
label("questions_title", "Питання розділу", "Вопросы раздела", "Section questions",
      "Perguntas da secção", "Pytania sekcji", "Fragen des Abschnitts", "Sectievragen")
label("type", "Тип питання", "Тип вопроса", "Question type", "Tipo de pergunta",
      "Typ pytania", "Fragetyp", "Vraagtype")
label("required", "Обов’язкове", "Обязательный", "Required", "Obrigatória",
      "Wymagane", "Erforderlich", "Verplicht")
label("unit", "Одиниця вимірювання", "Единица измерения", "Unit",
      "Unidade", "Jednostka", "Einheit", "Eenheid")
label("condition", "Умова показу задана", "Условие показа задано", "Display condition configured",
      "Condição de apresentação definida", "Ustawiono warunek wyświetlania",
      "Anzeigebedingung festgelegt", "Weergavevoorwaarde ingesteld")
label("options", "Варіантів відповіді", "Вариантов ответа", "Answer options",
      "Opções de resposta", "Opcje odpowiedzi", "Antwortoptionen", "Antwoordopties")
label("yes", "Так", "Да", "Yes", "Sim", "Tak", "Ja", "Ja")
label("no", "Ні", "Нет", "No", "Não", "Nie", "Nein", "Nee")
label("refresh_structure", "Оновити структуру", "Обновить структуру", "Refresh structure",
      "Atualizar estrutura", "Odśwież strukturę", "Struktur aktualisieren", "Structuur vernieuwen")
label("back_sections", "До розділів", "К разделам", "Back to sections",
      "Voltar às secções", "Wróć do sekcji", "Zu den Abschnitten", "Terug naar secties")
label("back_questions", "До питань розділу", "К вопросам раздела", "Back to section questions",
      "Voltar às perguntas", "Wróć do pytań sekcji", "Zu den Abschnittsfragen", "Terug naar sectievragen")
label("back_draft", "До чернетки", "К черновику", "Back to draft",
      "Voltar ao rascunho", "Wróć do wersji roboczej", "Zum Entwurf", "Terug naar concept")
label("conflict", "Чернетка змінилася. Оновіть структуру перед продовженням.",
      "Черновик изменился. Обновите структуру перед продолжением.",
      "The draft changed. Refresh the structure before continuing.",
      "O rascunho mudou. Atualize a estrutura antes de continuar.",
      "Wersja robocza uległa zmianie. Odśwież strukturę przed kontynuowaniem.",
      "Der Entwurf wurde geändert. Aktualisieren Sie die Struktur, bevor Sie fortfahren.",
      "Het concept is gewijzigd. Vernieuw de structuur voordat u verdergaat.")
label("BOOLEAN", "Так / ні", "Да / нет", "Yes / no", "Sim / não", "Tak / nie", "Ja / nein", "Ja / nee")
label("NUMBER", "Число", "Число", "Number", "Número", "Liczba", "Zahl", "Getal")
label("TEXT", "Текст", "Текст", "Text", "Texto", "Tekst", "Text", "Tekst")
label("SINGLE_CHOICE", "Один варіант", "Один вариант", "Single choice",
      "Escolha única", "Jeden wybór", "Einzelauswahl", "Enkele keuze")
label("MULTI_CHOICE", "Кілька варіантів", "Несколько вариантов", "Multiple choice",
      "Escolha múltipla", "Wielokrotny wybór", "Mehrfachauswahl", "Meerdere keuzes")
label("DATE", "Дата", "Дата", "Date", "Data", "Data", "Datum", "Datum")
label("PHOTO", "Фото", "Фото", "Photo", "Fotografia", "Zdjęcie", "Foto", "Foto")
label("ELEMENT", "Елемент", "Элемент", "Element", "Elemento", "Element", "Element", "Element")
label("CALCULATED", "Розрахункове значення", "Расчётное значение", "Calculated value",
      "Valor calculado", "Wartość obliczana", "Berechneter Wert", "Berekende waarde")


label("add_question", "Додати питання", "Добавить вопрос", "Add question",
      "Adicionar pergunta", "Dodaj pytanie", "Frage hinzufügen", "Vraag toevoegen")
label("pick_question_type", "Виберіть тип відповіді.", "Выберите тип ответа.", "Choose the answer type.",
      "Escolha o tipo de resposta.", "Wybierz typ odpowiedzi.", "Wählen Sie den Antworttyp.",
      "Kies het antwoordtype.")
label("ask_question_required", "Зробити питання обов’язковим?", "Сделать вопрос обязательным?",
      "Make the question required?", "Tornar a pergunta obrigatória?", "Uczynić pytanie obowiązkowym?",
      "Soll die Frage verpflichtend sein?", "De vraag verplicht maken?")
label("enter_question", "Введіть текст питання одним рядком (1–120 символів).",
      "Введите текст вопроса одной строкой (1–120 символов).",
      "Enter the question on one line (1–120 characters).",
      "Introduza a pergunta numa linha (1–120 caracteres).",
      "Wpisz pytanie w jednym wierszu (1–120 znaków).",
      "Geben Sie die Frage in einer Zeile ein (1–120 Zeichen).",
      "Voer de vraag in op één regel (1–120 tekens).")
label("question_added", "Питання додано.", "Вопрос добавлен.", "Question added.",
      "Pergunta adicionada.", "Dodano pytanie.", "Frage hinzugefügt.", "Vraag toegevoegd.")
label("open_question", "Відкрити питання", "Открыть вопрос", "Open question",
      "Abrir pergunta", "Otwórz pytanie", "Frage öffnen", "Vraag openen")


label("enter_options",
      "Надішліть варіанти, по одному на рядок. Можна кількома повідомленнями, до {limit} варіантів.",
      "Отправьте варианты по одному на строку. Можно несколькими сообщениями, до {limit} вариантов.",
      "Send one option per line. You can use several messages, up to {limit} options.",
      "Envie uma opção por linha. Pode usar várias mensagens, até {limit} opções.",
      "Wyślij każdy wariant w osobnym wierszu. Możesz użyć kilku wiadomości, do {limit} opcji.",
      "Senden Sie eine Option pro Zeile. Mehrere Nachrichten sind möglich, bis zu {limit} Optionen.",
      "Stuur één optie per regel. Meerdere berichten zijn mogelijk, tot {limit} opties.")
label("invalid_options",
      "Кожен варіант має містити 1–120 символів. Загалом можна додати до {limit} варіантів.",
      "Каждый вариант должен содержать 1–120 символов. Всего можно добавить до {limit} вариантов.",
      "Each option must contain 1–120 characters. You can add up to {limit} options in total.",
      "Cada opção deve ter 1–120 caracteres. Pode adicionar até {limit} opções no total.",
      "Każda opcja musi mieć 1–120 znaków. Łącznie możesz dodać do {limit} opcji.",
      "Jede Option muss 1–120 Zeichen enthalten. Insgesamt sind bis zu {limit} Optionen möglich.",
      "Elke optie moet 1–120 tekens bevatten. In totaal kun je maximaal {limit} opties toevoegen.")
label("review_options", "Переглянути питання", "Просмотреть вопрос", "Review question",
      "Rever pergunta", "Sprawdź pytanie", "Frage prüfen", "Vraag bekijken")


label("pick_photo_policy", "Виберіть вимогу до фото.", "Выберите требование к фото.",
      "Choose the photo requirement.", "Escolha o requisito de fotografia.",
      "Wybierz wymaganie dotyczące zdjęcia.", "Wählen Sie die Fotoanforderung.",
      "Kies de fotovereiste.")
label("pick_formula_type", "Виберіть формулу розрахунку.", "Выберите формулу расчёта.",
      "Choose the calculation formula.", "Escolha a fórmula de cálculo.",
      "Wybierz formułę obliczeń.", "Wählen Sie die Berechnungsformel.", "Kies de rekenformule.")
label("photo_policy", "Фото", "Фото", "Photo", "Fotografia", "Zdjęcie", "Foto", "Foto")
label("formula_type", "Формула", "Формула", "Formula", "Fórmula", "Formuła", "Formel", "Formule")
label("photo_policy_NONE", "Без вимоги фото", "Без требования фото", "No photo requirement",
      "Sem exigência de fotografia", "Bez wymogu zdjęcia", "Keine Fotopflicht", "Geen foto vereist")
label("no_formula", "Без формули", "Без формулы", "No formula",
      "Sem fórmula", "Bez formuły", "Ohne Formel", "Geen formule")
label("photo_policy_OPTIONAL", "Необов’язкове", "Необязательно", "Optional",
      "Opcional", "Opcjonalne", "Optional", "Optioneel")
label("photo_policy_REQUIRED", "Обов’язкове", "Обязательно", "Required",
      "Obrigatória", "Wymagane", "Erforderlich", "Verplicht")

for formula, translations in (
    ("DIRECT", "Пряме значення|Прямое значение|Direct value|Valor direto|Wartość bezpośrednia|Direkter Wert|Directe waarde"),
    ("RECTANGLE", "Площа прямокутника|Площадь прямоугольника|Rectangle area|Área do retângulo|Pole prostokąta|Rechteckfläche|Oppervlakte rechthoek"),
    ("WALL_AREA", "Площа стіни|Площадь стены|Wall area|Área da parede|Powierzchnia ściany|Wandfläche|Wandoppervlakte"),
    ("WALL_NET_AREA", "Площа стіни без отворів|Площадь стены без проёмов|Net wall area|Área líquida da parede|Powierzchnia ściany bez otworów|Nettowandfläche|Netto wandoppervlakte"),
    ("PERCENT_OF_BASE", "Відсоток від бази|Процент от базы|Percentage of base|Percentagem da base|Procent wartości bazowej|Prozentsatz vom Basiswert|Percentage van basiswaarde"),
    ("PERIMETER", "Периметр|Периметр|Perimeter|Perímetro|Obwód|Umfang|Omtrek"),
    ("REVEAL_THREE_SIDES", "Укіс із трьох боків|Откос с трёх сторон|Three-sided reveal|Vão em três lados|Ościeże z trzech stron|Dreiseitige Laibung|Driezijdige dagkant"),
    ("LINEAR_LENGTH", "Лінійна довжина|Линейная длина|Linear length|Comprimento linear|Długość liniowa|Lineare Länge|Lineaire lengte"),
    ("COUNT", "Кількість|Количество|Count|Quantidade|Liczba|Anzahl|Aantal"),
    ("VOLUME", "Об’єм|Объём|Volume|Volume|Objętość|Volumen|Volume"),
):
    label("formula_type_" + formula, *translations.split("|"))


def question_detail_text(question, language):
    lines = []
    for field in ("photo_policy", "formula_type"):
        value = question.get(field)
        if value not in (None, "NONE"):
            lines.append(tr(field, language) + " · " + tr(field + "_" + value, language))
    return "".join("\n" + line for line in lines)


label("pick_unit", "Виберіть одиницю вимірювання.", "Выберите единицу измерения.",
      "Choose a unit of measurement.", "Escolha uma unidade de medida.",
      "Wybierz jednostkę miary.", "Wählen Sie eine Maßeinheit.", "Kies een maateenheid.")
label("no_unit", "Без одиниці", "Без единицы", "No unit", "Sem unidade",
      "Bez jednostki", "Ohne Einheit", "Zonder eenheid")


label("edit_condition", "Умова показу", "Условие показа", "Display condition",
      "Condição de apresentação", "Warunek wyświetlania", "Anzeigebedingung", "Weergavevoorwaarde")
label("condition_pick_source",
      "Виберіть попереднє питання, від відповіді на яке залежить показ.",
      "Выберите предыдущий вопрос, от ответа на который зависит показ.",
      "Choose the earlier question whose answer controls visibility.",
      "Escolha a pergunta anterior cuja resposta controla a apresentação.",
      "Wybierz wcześniejsze pytanie, którego odpowiedź steruje wyświetlaniem.",
      "Wählen Sie die frühere Frage, deren Antwort die Anzeige steuert.",
      "Kies de eerdere vraag waarvan het antwoord de weergave bepaalt.")
label("condition_no_sources",
      "Поки немає попередніх питань типу «Так / ні» або «Один варіант».",
      "Пока нет предыдущих вопросов типа «Да / нет» или «Один вариант».",
      "There are no earlier yes/no or single-choice questions.",
      "Ainda não há perguntas anteriores de sim/não ou escolha única.",
      "Brak wcześniejszych pytań typu tak/nie lub jednokrotnego wyboru.",
      "Es gibt keine früheren Ja/Nein- oder Einfachauswahlfragen.",
      "Er zijn geen eerdere ja/nee-vragen of vragen met één antwoord.")
label("condition_pick_answer", "Виберіть відповідь, за якої питання буде видно.",
      "Выберите ответ, при котором вопрос будет виден.", "Choose the answer that shows this question.",
      "Escolha a resposta que apresenta esta pergunta.", "Wybierz odpowiedź, która wyświetli to pytanie.",
      "Wählen Sie die Antwort, bei der diese Frage angezeigt wird.",
      "Kies het antwoord waarbij deze vraag wordt getoond.")
label("condition_when", "Показувати питання за такої відповіді",
      "Показывать вопрос при таком ответе", "Show the question for this answer",
      "Mostrar a pergunta com esta resposta", "Wyświetl pytanie przy tej odpowiedzi",
      "Frage bei dieser Antwort anzeigen", "Toon de vraag bij dit antwoord")
label("condition_clear", "Прибрати умову", "Убрать условие", "Remove condition",
      "Remover condição", "Usuń warunek", "Bedingung entfernen", "Voorwaarde verwijderen")
label("condition_clear_review", "Прибрати додаткову умову показу цього питання?",
      "Убрать дополнительное условие показа этого вопроса?",
      "Remove this question’s additional display condition?",
      "Remover a condição adicional de apresentação desta pergunta?",
      "Usunąć dodatkowy warunek wyświetlania tego pytania?",
      "Die zusätzliche Anzeigebedingung für diese Frage entfernen?",
      "De extra weergavevoorwaarde van deze vraag verwijderen?")
label("to_question", "До питання", "К вопросу", "Back to question",
      "Voltar à pergunta", "Wróć do pytania", "Zurück zur Frage", "Terug naar de vraag")


label("advanced_rules", "Розширені правила", "Расширенные правила", "Advanced rules",
      "Regras avançadas", "Reguły zaawansowane", "Erweiterte Regeln", "Geavanceerde regels")
label("rule_option", "Варіанти відповіді", "Варианты ответа", "Answer options",
      "Opções de resposta", "Opcje odpowiedzi", "Antwortoptionen", "Antwoordopties")
label("option_add", "Додати варіант", "Добавить вариант", "Add option",
      "Adicionar opção", "Dodaj opcję", "Option hinzufügen", "Optie toevoegen")
label("option_remove", "Видалити варіант", "Удалить вариант", "Remove option",
      "Remover opção", "Usuń opcję", "Option entfernen", "Optie verwijderen")
label("option_input", "Введіть назву варіанта мовою оригіналу, до 120 символів.",
      "Введите название варианта на языке оригинала, до 120 символов.",
      "Enter the option in the original language, up to 120 characters.",
      "Introduza a opção no idioma original, até 120 caracteres.",
      "Wpisz opcję w języku oryginału, do 120 znaków.",
      "Option in der Originalsprache eingeben, bis zu 120 Zeichen.",
      "Voer de optie in de oorspronkelijke taal in, maximaal 120 tekens.")
label("option_invalid", "Перевірте назву. Не можна видалити останній варіант або варіант, який використовує умова.",
      "Проверьте название. Нельзя удалить последний вариант или вариант, используемый в условии.",
      "Check the label. The last option and options used by a condition cannot be removed.",
      "Verifique o nome. Não pode remover a última opção ou uma opção usada numa condição.",
      "Sprawdź nazwę. Nie można usunąć ostatniej opcji ani opcji użytej w warunku.",
      "Bezeichnung prüfen. Die letzte Option und Optionen in Bedingungen können nicht entfernt werden.",
      "Controleer de naam. De laatste optie en opties in voorwaarden kunnen niet worden verwijderd.")
label("rule_show_if", "Умова показу · JSON", "Условие показа · JSON", "Display condition · JSON",
      "Condição de apresentação · JSON", "Warunek wyświetlenia · JSON", "Anzeigebedingung · JSON", "Weergavevoorwaarde · JSON")
label("rule_input_schema", "Схема введення · JSON", "Схема ввода · JSON", "Input schema · JSON",
      "Esquema de entrada · JSON", "Schemat danych wejściowych · JSON", "Eingabeschema · JSON", "Invoerschema · JSON")
label("rule_validation_schema", "Схема перевірки · JSON", "Схема проверки · JSON", "Validation schema · JSON",
      "Esquema de validação · JSON", "Schemat walidacji · JSON", "Validierungsschema · JSON", "Validatieschema · JSON")
label("rule_input", "Надішліть повний JSON вибраного правила. Можна кількома повідомленнями.",
      "Отправьте полный JSON выбранного правила. Можно несколькими сообщениями.",
      "Send the complete JSON for this rule. You can use multiple messages.",
      "Envie o JSON completo desta regra. Pode usar várias mensagens.",
      "Wyślij pełny JSON tej reguły. Możesz użyć kilku wiadomości.",
      "Senden Sie den vollständigen JSON-Code dieser Regel, bei Bedarf in mehreren Nachrichten.",
      "Stuur de volledige JSON voor deze regel. Meerdere berichten zijn mogelijk.")
label("rule_condition_hint", "Для груп умов використовуйте all або any. Коди попередніх питань показані вище.",
      "Для групп условий используйте all или any. Коды предыдущих вопросов показаны выше.",
      "Use all or any to group conditions. See the earlier question codes above.",
      "Use all ou any para agrupar condições. Os códigos das perguntas anteriores estão acima.",
      "Użyj all lub any do grupowania warunków. Kody wcześniejszych pytań są powyżej.",
      "Verwenden Sie all oder any für Gruppen. Die Codes früherer Fragen stehen oben.",
      "Gebruik all of any voor groepen. De codes van eerdere vragen staan hierboven.")
label("rule_reference_codes", "Коди попередніх питань", "Коды предыдущих вопросов", "Earlier question codes",
      "Códigos das perguntas anteriores", "Kody wcześniejszych pytań", "Codes früherer Fragen", "Codes van eerdere vragen")
label("rule_received", "Символів введено: {count}", "Введено символов: {count}", "Characters entered: {count}",
      "Caracteres introduzidos: {count}", "Wpisane znaki: {count}", "Eingegebene Zeichen: {count}", "Ingevoerde tekens: {count}")
label("rule_preview", "Перевірити й переглянути", "Проверить и просмотреть", "Validate and preview",
      "Validar e pré-visualizar", "Sprawdź i wyświetl", "Prüfen und ansehen", "Valideren en bekijken")
label("rule_reset", "Очистити введене", "Очистить введённое", "Clear entered text",
      "Limpar texto introduzido", "Wyczyść wpisany tekst", "Eingegebenen Text löschen", "Ingevoerde tekst wissen")
label("rule_clear", "Прибрати збережене правило", "Убрать сохранённое правило", "Remove saved rule",
      "Remover regra guardada", "Usuń zapisaną regułę", "Gespeicherte Regel entfernen", "Opgeslagen regel verwijderen")
label("rule_invalid", "JSON або правило недійсні. Перевірте структуру, коди питань і межі.",
      "JSON или правило недействительны. Проверьте структуру, коды вопросов и границы.",
      "The JSON or rule is invalid. Check the structure, question codes and bounds.",
      "O JSON ou a regra são inválidos. Verifique a estrutura, os códigos e os limites.",
      "JSON lub reguła są nieprawidłowe. Sprawdź strukturę, kody pytań i granice.",
      "JSON oder Regel sind ungültig. Prüfen Sie Struktur, Fragecodes und Grenzen.",
      "De JSON of regel is ongeldig. Controleer de structuur, vraagcodes en grenzen.")
label("rule_too_large", "Правило перевищує ліміт розміру шаблону.",
      "Правило превышает лимит размера шаблона.", "The rule exceeds the template size limit.",
      "A regra excede o limite de tamanho do modelo.", "Reguła przekracza limit rozmiaru szablonu.",
      "Die Regel überschreitet die Größengrenze der Vorlage.", "De regel overschrijdt de maximale sjabloongrootte.")


label("bind_work_type", "Прив’язати вид роботи", "Привязать вид работы", "Link work type",
      "Associar tipo de trabalho", "Powiąż rodzaj pracy", "Arbeitsart verknüpfen", "Werktype koppelen")
label("binding_MASTER", "Системний довідник", "Системный справочник", "System catalog",
      "Catálogo do sistema", "Katalog systemowy", "Systemkatalog", "Systeemcatalogus")
label("binding_ORGANIZATION", "Види робіт організації", "Виды работ организации", "Organization work types",
      "Tipos de trabalho da organização", "Rodzaje prac organizacji", "Arbeitsarten der Organisation", "Werktypen van de organisatie")
label("binding_sources", "До вибору довідника", "К выбору справочника", "Choose another catalog",
      "Escolher outro catálogo", "Wybierz inny katalog", "Anderen Katalog wählen", "Andere catalogus kiezen")
label("pick_binding_work", "Виберіть опублікований вид роботи.", "Выберите опубликованный вид работы.",
      "Choose a published work type.", "Escolha um tipo de trabalho publicado.",
      "Wybierz opublikowany rodzaj pracy.", "Wählen Sie eine veröffentlichte Arbeitsart.",
      "Kies een gepubliceerd werktype.")
label("binding_no_work", "На цій сторінці немає доступних опублікованих видів робіт.",
      "На этой странице нет доступных опубликованных видов работ.",
      "There are no available published work types on this page.",
      "Não há tipos de trabalho publicados disponíveis nesta página.",
      "Na tej stronie nie ma dostępnych opublikowanych rodzajów prac.",
      "Auf dieser Seite sind keine verfügbaren veröffentlichten Arbeitsarten vorhanden.",
      "Op deze pagina staan geen beschikbare gepubliceerde werktypen.")
label("binding_policy", "Виберіть, яку версію використовувати в нових замірах.",
      "Выберите, какую версию использовать в новых замерах.",
      "Choose the version policy for new surveys.", "Escolha a política de versão para novos levantamentos.",
      "Wybierz zasady wersjonowania dla nowych pomiarów.", "Wählen Sie die Version für neue Aufmaße.",
      "Kies het versiebeleid voor nieuwe opmetingen.")
label("binding_current", "Поточна опублікована версія", "Текущая опубликованная версия",
      "Current published version", "Versão publicada atual", "Bieżąca opublikowana wersja",
      "Aktuell veröffentlichte Version", "Huidige gepubliceerde versie")
label("binding_pin", "Зафіксувати вибрану версію", "Закрепить выбранную версию",
      "Pin selected version", "Fixar versão selecionada", "Przypnij wybraną wersję",
      "Ausgewählte Version fixieren", "Geselecteerde versie vastzetten")
label("binding_PINNED", "Зафіксована версія", "Закреплённая версия", "Pinned version",
      "Versão fixada", "Przypięta wersja", "Fixierte Version", "Vastgezette versie")
label("pinned_missing", "Закріплена версія недоступна. Перевірте прив’язку.",
      "Закреплённая версия недоступна. Проверьте привязку.",
      "Pinned version unavailable. Check the link.",
      "Versão fixada indisponível. Verifique a associação.",
      "Przypięta wersja jest niedostępna. Sprawdź powiązanie.",
      "Fixierte Version nicht verfügbar. Verknüpfung prüfen.",
      "Vastgezette versie niet beschikbaar. Controleer de koppeling.")
label("binding_unavailable", "Вид роботи зараз недоступний. Перевірте прив’язку.",
      "Вид работы сейчас недоступен. Проверьте привязку.",
      "The work type is currently unavailable. Check the link.",
      "O tipo de trabalho não está disponível. Verifique a associação.",
      "Typ pracy jest obecnie niedostępny. Sprawdź powiązanie.",
      "Die Arbeitsart ist derzeit nicht verfügbar. Verknüpfung prüfen.",
      "Het werktype is momenteel niet beschikbaar. Controleer de koppeling.")
label("binding_continue", "Продовжити пошук у довіднику", "Продолжить поиск в справочнике",
      "Continue searching the catalog", "Continuar a pesquisa no catálogo",
      "Kontynuuj wyszukiwanie w katalogu", "Suche im Katalog fortsetzen",
      "Verder zoeken in de catalogus")
label("binding_partial", "Пошук у довіднику ще не завершено.",
      "Поиск в справочнике ещё не завершён.", "The catalog search is still in progress.",
      "A pesquisa no catálogo ainda não terminou.", "Wyszukiwanie w katalogu jeszcze się nie zakończyło.",
      "Die Katalogsuche ist noch nicht abgeschlossen.", "Het zoeken in de catalogus is nog niet voltooid.")
label("binding_clear", "Прибрати прив’язку", "Убрать привязку", "Remove link",
      "Remover associação", "Usuń powiązanie", "Verknüpfung entfernen", "Koppeling verwijderen")
label("binding_none", "Вид роботи не прив’язано", "Вид работы не привязан", "No work type linked",
      "Nenhum tipo de trabalho associado", "Nie powiązano rodzaju pracy",
      "Keine Arbeitsart verknüpft", "Geen werktype gekoppeld")


def binding_text(question, language):
    source = question.get("work_type_source")
    if source is None:
        return "\n" + tr("binding_none", language)
    policy = "binding_PINNED" if question["work_type_version_policy"] == "PINNED" else "binding_current"
    return "\n" + tr("binding_" + source, language) + " · " + tr(policy, language)


label("add_custom_phase", "Додати власний етап", "Добавить свой этап", "Add custom phase",
      "Adicionar fase própria", "Dodaj własny etap", "Eigene Phase hinzufügen", "Eigen werkfase toevoegen")
label("pick_phase_anchor", "Виберіть, після якого базового етапу буде власний.",
      "Выберите, после какого базового этапа будет свой этап.",
      "Choose the base phase after which the custom phase will appear.",
      "Escolha a fase de base após a qual aparece a fase própria.",
      "Wybierz etap bazowy, po którym pojawi się własny etap.",
      "Wählen Sie die Basisphase, nach der die eigene Phase angezeigt wird.",
      "Kies de basisfase waarna de eigen fase verschijnt.")
label("after_base_phase", "Після базового етапу", "После базового этапа", "After base phase",
      "Após a fase de base", "Po etapie bazowym", "Nach Basisphase", "Na basisfase")
label("move_custom_phase", "Змінити місце етапу", "Изменить позицию этапа", "Move custom phase",
      "Mover fase própria", "Przenieś własny etap", "Eigene Phase verschieben", "Eigen werkfase verplaatsen")


label("details", "Значення за замовчуванням і підказки", "Значение по умолчанию и подсказки",
      "Default value and hints", "Valor predefinido e dicas", "Wartość domyślna i wskazówki",
      "Standardwert und Hinweise", "Standaardwaarde en hints")
label("rule_ORG_CONSTANT", "Константа організації", "Константа организации", "Organization constant",
      "Constante da organização", "Stała organizacji", "Organisationskonstante", "Organisatieconstante")
label("rule_PROJECT_VALUE", "Поле об’єкта", "Поле объекта", "Project field",
      "Campo do projeto", "Pole projektu", "Projektfeld", "Projectveld")
label("rule_help_text", "Текст підказки", "Текст подсказки", "Hint text",
      "Texto da dica", "Tekst wskazówki", "Hinweistext", "Hinttekst")
label("rule_help_media_ref", "Ключ медіа підказки", "Ключ медиа подсказки", "Hint media key",
      "Chave do ficheiro da dica", "Klucz multimediów wskazówki", "Medienschlüssel des Hinweises", "Mediasleutel van de hint")
label("detail_clear", "Прибрати значення", "Удалить значение", "Clear value",
      "Remover valor", "Usuń wartość", "Wert entfernen", "Waarde wissen")
label("key_input", "Введіть ключ до 128 символів. Почніть з латинської літери. Далі можна A–Z, a–z, 0–9, _.-",
      "Введите ключ до 128 символов. Начните с латинской буквы. Далее можно A–Z, a–z, 0–9, _.-",
      "Enter a key of up to 128 characters. Start with a Latin letter. Then use A–Z, a–z, 0–9, _.-",
      "Introduza uma chave até 128 caracteres. Comece por uma letra latina. Depois use A–Z, a–z, 0–9, _.-",
      "Wpisz klucz do 128 znaków. Zacznij od litery łacińskiej. Dalej użyj A–Z, a–z, 0–9, _.-",
      "Schlüssel mit bis zu 128 Zeichen eingeben. Beginnen Sie mit einem lateinischen Buchstaben. Danach A–Z, a–z, 0–9, _.-",
      "Voer een sleutel van maximaal 128 tekens in. Begin met een Latijnse letter. Daarna A–Z, a–z, 0–9, _.-")
label("help_input", "Введіть підказку мовою оригіналу в одному рядку до 120 символів.",
      "Введите подсказку на языке оригинала в одной строке до 120 символов.",
      "Enter a one-line hint in the original language, up to 120 characters.",
      "Escreva a dica no idioma original numa linha de até 120 caracteres.",
      "Wpisz wskazówkę w języku oryginału w jednym wierszu do 120 znaków.",
      "Hinweis in der Originalsprache in einer Zeile mit bis zu 120 Zeichen eingeben.",
      "Voer de hint in de oorspronkelijke taal in op één regel van maximaal 120 tekens.")
label("detail_invalid", "Перевірте формат і довжину значення.", "Проверьте формат и длину значения.",
      "Check the value format and length.", "Verifique o formato e o tamanho do valor.",
      "Sprawdź format i długość wartości.", "Format und Länge des Werts prüfen.", "Controleer het formaat en de lengte.")


def tr(key, language):
    if key not in LABELS:
        return common_tr(key, language)
    code = (language or "ru").lower().split("-", 1)[0]
    return LABELS[key].get(code, LABELS[key]["ru"])

# CON_033_TELEGRAM_ADD_SIMPLE_QUESTION_V1

# CON_033_TELEGRAM_CHOICE_QUESTIONS_V1

# CON_033_TELEGRAM_EXTENDED_QUESTION_TYPES_V1

# CON_037_TELEGRAM_QUESTION_UNIT_V1

# CON_038_TELEGRAM_DISPLAY_CONDITION_V1

# CON_038_TELEGRAM_ADVANCED_RULES_V1

# CON_039_TELEGRAM_QUESTION_BINDING_V1

# CON_039A_TELEGRAM_CUSTOM_PHASES_V1
