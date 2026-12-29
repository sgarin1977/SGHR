"""Localized navigation and statuses for the organization work catalog."""
from collections import Counter
import json
from html import escape

from ui.construction_stage2_settings import LANGUAGES, tr as settings_tr
from ui.construction_pricing_profiles import tr as pricing_tr


WORDS = {
    "nav_settings": tuple("← До налаштувань|← К настройкам|← Back to settings|← Voltar às definições|← Wróć do ustawień|← Zu den Einstellungen|← Terug naar instellingen".split("|")),
    "nav_organization": tuple("🏗 До організації|🏗 К организации|🏗 Back to organization|🏗 Voltar à organização|🏗 Wróć do organizacji|🏗 Zur Organisation|🏗 Terug naar organisatie".split("|")),
    "nav_work_types": tuple("← До видів робіт|← К видам работ|← Back to work types|← Voltar aos tipos de trabalho|← Wróć do typów prac|← Zurück zu den Arbeitstypen|← Terug naar werktypen".split("|")),
    "page_first": tuple("↤ На першу сторінку|↤ На первую страницу|↤ First page|↤ Primeira página|↤ Pierwsza strona|↤ Erste Seite|↤ Eerste pagina".split("|")),
    "page_previous": tuple("← Попередня сторінка|← Предыдущая страница|← Previous page|← Página anterior|← Poprzednia strona|← Vorherige Seite|← Vorige pagina".split("|")),
    "page_next": tuple("Наступна сторінка →|Следующая страница →|Next page →|Página seguinte →|Następna strona →|Nächste Seite →|Volgende pagina →".split("|")),
    "orgedit_title": tuple("Редагувати чернетку виду роботи|Редактировать черновик вида работы|Edit work type draft|Editar rascunho do tipo de trabalho|Edytuj szkic typu pracy|Arbeitstypentwurf bearbeiten|Concept van werktype bewerken".split("|")),
    "orgedit_category": tuple("Категорія|Категория|Category|Categoria|Kategoria|Kategorie|Categorie".split("|")),
    "orgedit_input_name": tuple("Введіть нову назву чернетки.|Введите новое название черновика.|Enter the new draft name.|Introduza o novo nome do rascunho.|Wpisz nową nazwę szkicu.|Geben Sie den neuen Entwurfsnamen ein.|Voer de nieuwe conceptnaam in.".split("|")),
    "orgedit_input_category_code": tuple("Введіть код категорії.|Введите код категории.|Enter the category code.|Introduza o código da categoria.|Wpisz kod kategorii.|Geben Sie den Kategoriecode ein.|Voer de categoriecode in.".split("|")),
    "orgedit_refresh": tuple("Оновити чернетку|Обновить черновик|Refresh draft|Atualizar rascunho|Odśwież szkic|Entwurf aktualisieren|Concept vernieuwen".split("|")),
    "orgcopy_new": (
        "Створити власний вид роботи",
        "Создать собственный вид работы",
        "Create an organization work type",
        "Criar um tipo de trabalho da organização",
        "Utwórz własny typ pracy",
        "Eigenen Arbeitstyp erstellen",
        "Eigen werktype maken",
    ),
    "orgcopy_new_name": (
        "Введіть назву виду роботи.",
        "Введите название вида работы.",
        "Enter the work type name.",
        "Introduza o nome do tipo de trabalho.",
        "Wpisz nazwę typu pracy.",
        "Geben Sie den Namen des Arbeitstyps ein.",
        "Voer de naam van het werktype in.",
    ),
    "orgcopy_start": tuple("Створити власну чернетку на основі цього виду|Создать свой черновик на основе этого вида|Create an organization draft from this type|Criar rascunho a partir deste tipo|Utwórz szkic na podstawie tego typu|Eigenen Entwurf aus diesem Typ erstellen|Maak een eigen concept van dit type".split("|")),
    "orgcopy_code": tuple("Введіть унікальний код нового виду роботи.|Введите уникальный код нового вида работы.|Enter a unique code for the new work type.|Introduza um código único para o novo tipo de trabalho.|Wpisz unikalny kod nowego typu pracy.|Geben Sie einen eindeutigen Code für den neuen Arbeitstyp ein.|Voer een unieke code in voor het nieuwe werktype.".split("|")),
    "orgcopy_name": tuple("Введіть нову назву мовою вихідної версії.|Введите новое название на языке исходной версии.|Enter the new name in the source version's language.|Introduza o novo nome no idioma da versão de origem.|Wpisz nową nazwę w języku wersji źródłowej.|Geben Sie den neuen Namen in der Sprache der Ausgangsversion ein.|Voer de nieuwe naam in de taal van de bronversie in.".split("|")),
    "orgcopy_code_label": tuple("Код:|Код:|Code:|Código:|Kod:|Code:|Code:".split("|")),
    "orgcopy_active": tuple("Виберіть активність нового виду роботи.|Выберите активность нового вида работы.|Choose whether the new work type is active.|Escolha se o novo tipo está ativo.|Wybierz, czy nowy typ jest aktywny.|Wählen Sie, ob der neue Arbeitstyp aktiv ist.|Kies of het nieuwe werktype actief is.".split("|")),
    "orgcopy_done": tuple("Чернетку створено.|Черновик создан.|Draft created.|Rascunho criado.|Szkic utworzono.|Entwurf erstellt.|Concept aangemaakt.".split("|")),
    "orgcopy_open": tuple("Відкрити чернетку|Открыть черновик|Open draft|Abrir rascunho|Otwórz szkic|Entwurf öffnen|Concept openen".split("|")),
    "orgcopy_change_code": tuple("Змінити код|Изменить код|Change code|Alterar código|Zmień kod|Code ändern|Code wijzigen".split("|")),
    "orgcopy_duplicate": tuple("Цей код уже використовується у вашій організації.|Этот код уже используется в вашей организации.|This code is already in use in your organization.|Este código já é utilizado na sua organização.|Ten kod jest już używany w Twojej organizacji.|Dieser Code wird in Ihrer Organisation bereits verwendet.|Deze code is al in gebruik binnen je organisatie.".split("|")),
    "types_home": tuple("Види робіт і параметри заміру|Виды работ и параметры замера|Work types and survey parameters|Tipos de trabalho e parâmetros de medição|Typy prac i parametry pomiaru|Arbeitstypen und Aufmaßparameter|Werktypen en meetparameters".split("|")),
    "org_types": tuple("Власні види робіт|Собственные виды работ|Organization work types|Tipos de trabalho da organização|Własne typy prac|Eigene Arbeitstypen|Eigen werktypen".split("|")),
    "type_DRAFT": tuple("Чернетка|Черновик|Draft|Rascunho|Szkic|Entwurf|Concept".split("|")),
    "type_PUBLISHED": tuple("Опубліковано|Опубликовано|Published|Publicado|Opublikowano|Veröffentlicht|Gepubliceerd".split("|")),
    "type_no_version": tuple("Версія відсутня|Версия отсутствует|No version|Sem versão|Brak wersji|Keine Version|Geen versie".split("|")),
    "master_saved": tuple("Налаштування збережено.|Настройки сохранены.|Settings saved.|Definições guardadas.|Ustawienia zapisano.|Einstellungen gespeichert.|Instellingen opgeslagen.".split("|")),
    "master_conflict": tuple("Налаштування змінилися. Відкрийте тип роботи зі списку знову.|Настройки изменились. Откройте тип работы из списка снова.|Settings changed. Reopen the work type from the list.|As definições mudaram. Volte a abrir o tipo na lista.|Ustawienia się zmieniły. Otwórz ponownie typ z listy.|Einstellungen wurden geändert. Öffnen Sie den Typ erneut aus der Liste.|Instellingen zijn gewijzigd. Open het type opnieuw vanuit de lijst.".split("|")),
    "master_types": tuple("Системні типи робіт|Системные типы работ|System work types|Tipos de trabalho do sistema|Systemowe typy prac|System-Arbeitstypen|Systeemwerktypen".split("|")),
    "master_version": tuple("Версія|Версия|Version|Versão|Wersja|Version|Versie".split("|")),
    "master_alias": tuple("Назва в організації:|Название в организации:|Organization label:|Nome na organização:|Nazwa w organizacji:|Name in der Organisation:|Naam in de organisatie:".split("|")),
    "master_enabled": tuple("Увімкнено для організації|Включён для организации|Enabled for the organization|Ativado para a organização|Włączony dla organizacji|Für die Organisation aktiviert|Ingeschakeld voor de organisatie".split("|")),
    "master_disabled": tuple("Вимкнено для організації|Отключён для организации|Disabled for the organization|Desativado para a organização|Wyłączony dla organizacji|Für die Organisation deaktiviert|Uitgeschakeld voor de organisatie".split("|")),
    "master_parameters": tuple("Параметри|Параметры|Parameters|Parâmetros|Parametry|Parameter|Parameters".split("|")),
    "import_apply": tuple("Застосувати ціни|Применить цены|Apply prices|Aplicar preços|Zastosuj ceny|Preise übernehmen|Prijzen toepassen".split("|")),
    "import_apply_yes": tuple("Підтвердити застосування|Подтвердить применение|Confirm price changes|Confirmar aplicação|Potwierdź zastosowanie|Preisänderungen bestätigen|Prijswijzigingen bevestigen".split("|")),
    "import_apply_review": tuple("Застосувати зміни з перегляду до цього прайсбука?|Применить изменения из просмотра к этому справочнику?|Apply the reviewed changes to this price book?|Aplicar as alterações revistas a esta tabela de preços?|Zastosować zmiany z podglądu do tego cennika?|Die geprüften Änderungen in diese Preisliste übernehmen?|De beoordeelde wijzigingen toepassen op deze prijslijst?".split("|")),
    "import_apply_retry": tuple("Відповідь не отримано. Повторіть підтвердження, щоб отримати результат.|Ответ не получен. Повторите подтверждение, чтобы получить результат.|No response. Confirm again to retrieve the result.|Sem resposta. Confirme novamente para obter o resultado.|Brak odpowiedzi. Potwierdź ponownie, aby uzyskać wynik.|Keine Antwort. Bestätigen Sie erneut, um das Ergebnis zu erhalten.|Geen antwoord. Bevestig opnieuw om het resultaat op te halen.".split("|")),
    "import_apply_job": tuple("Запит на застосування в черзі.|Запрос на применение в очереди.|Price changes are queued.|As alterações de preços estão em fila.|Zmiany cen oczekują w kolejce.|Preisänderungen sind in der Warteschlange.|De prijswijzigingen staan in de wachtrij.".split("|")),
    "import_apply_running": tuple("Застосовуємо ціни|Применяем цены|Applying prices|A aplicar preços|Stosowanie cen|Preise werden übernommen|Prijzen worden toegepast".split("|")),
    "import_applied": tuple("Ціни з імпорту застосовано.|Цены из импорта применены.|Imported prices applied.|Preços importados aplicados.|Zaimportowane ceny zostały zastosowane.|Importierte Preise wurden übernommen.|Geïmporteerde prijzen zijn toegepast.".split("|")),
    "import_apply_cancelled": tuple("Застосування скасовано.|Применение отменено.|Applying prices was cancelled.|A aplicação foi cancelada.|Stosowanie cen anulowano.|Die Preisübernahme wurde abgebrochen.|Het toepassen is geannuleerd.".split("|")),
    "import_apply_failed": tuple("Не вдалося застосувати ціни.|Не удалось применить цены.|Could not apply prices.|Não foi possível aplicar os preços.|Nie udało się zastosować cen.|Die Preise konnten nicht übernommen werden.|De prijzen konden niet worden toegepast.".split("|")),
    "import_apply_changed": tuple("Прайсбук змінився. Підготуйте новий перегляд.|Справочник изменился. Подготовьте новый просмотр.|The price book changed. Prepare a new preview.|A tabela de preços mudou. Prepare uma nova pré-visualização.|Cennik się zmienił. Przygotuj nowy podgląd.|Die Preisliste hat sich geändert. Erstellen Sie eine neue Vorschau.|De prijslijst is gewijzigd. Maak een nieuw voorbeeld.".split("|")),
    "preview_create": tuple("Нові|Новые|New|Novas|Nowe|Neu|Nieuw".split("|")),
    "preview_update": tuple("Оновлення|Обновления|Updates|Atualizações|Aktualizacje|Änderungen|Updates".split("|")),
    "preview_unchanged": tuple("Без змін|Без изменений|Unchanged|Sem alterações|Bez zmian|Unverändert|Ongewijzigd".split("|")),
    "preview_invalid": tuple("З помилками|С ошибками|Invalid|Com erros|Z błędami|Fehlerhaft|Met fouten".split("|")),
    "preview_duplicate": tuple("Дублікати|Дубли|Duplicates|Duplicados|Duplikaty|Duplikate|Dubbele regels".split("|")),
    "preview_unit": tuple("Помилки одиниць|Ошибки единиц|Unit errors|Erros de unidade|Błędy jednostek|Einheitenfehler|Eenheidsfouten".split("|")),
    "preview_missing_work": tuple("Роботу не знайдено|Работа не найдена|Work item missing|Trabalho não encontrado|Nie znaleziono pracy|Arbeit nicht gefunden|Werk niet gevonden".split("|")),
    "preview_no_price": tuple("Ціна відсутня|Цена отсутствует|Price missing|Preço em falta|Brak ceny|Preis fehlt|Prijs ontbreekt".split("|")),
    "preview_bad_price": tuple("Некоректна ціна|Некорректная цена|Invalid price|Preço inválido|Nieprawidłowa cena|Ungültiger Preis|Ongeldige prijs".split("|")),
    "preview_cost_plus": tuple("Ціна з надбавкою|Цена с наценкой|Cost-plus price|Preço com margem|Cena z narzutem|Preis mit Aufschlag|Prijs met opslag".split("|")),
    "preview_empty": tuple("На аркуші немає рядків із цінами.|На листе нет строк с ценами.|The sheet contains no price rows.|A folha não contém linhas de preços.|Arkusz nie zawiera wierszy cen.|Das Blatt enthält keine Preiszeilen.|Het blad bevat geen prijsregels.".split("|")),
    "import_prices": ("Імпорт цін із XLSX", "Импорт цен из XLSX", "Import prices from XLSX", "Importar preços de XLSX", "Importuj ceny z XLSX", "Preise aus XLSX importieren", "Prijzen uit XLSX importeren"),
    "import_file": ("Надішліть файл .xlsx до 20 МБ.", "Отправьте файл .xlsx до 20 МБ.", "Send an .xlsx file up to 20 MB.", "Envie um ficheiro .xlsx até 20 MB.", "Wyślij plik .xlsx do 20 MB.", "Senden Sie eine .xlsx-Datei bis 20 MB.", "Stuur een .xlsx-bestand van maximaal 20 MB."),
    "import_sheet": ("Введіть точну назву аркуша Excel (до 31 символу).", "Введите точное название листа Excel (до 31 символа).", "Enter the exact Excel sheet name (up to 31 characters).", "Introduza o nome exato da folha de Excel (até 31 caracteres).", "Wpisz dokładną nazwę arkusza Excel (do 31 znaków).", "Geben Sie den genauen Namen des Excel-Blatts ein (bis zu 31 Zeichen).", "Voer de exacte naam van het Excel-blad in (maximaal 31 tekens)."),
    "import_sheet_label": ("Аркуш:", "Лист:", "Sheet:", "Folha:", "Arkusz:", "Blatt:", "Blad:"),
    "import_review": ("Підготуйте попередній перегляд.", "Подготовьте предварительный просмотр.", "Prepare the preview.", "Prepare a pré-visualização.", "Przygotuj podgląd.", "Bereiten Sie die Vorschau vor.", "Bereid het voorbeeld voor."),
    "import_preview": ("Підготувати перегляд", "Подготовить просмотр", "Prepare preview", "Preparar pré-visualização", "Przygotuj podgląd", "Vorschau vorbereiten", "Voorbeeld voorbereiden"),
    "import_retry": ("Не вдалося отримати відповідь. Натисніть кнопку перегляду ще раз.", "Не удалось получить ответ. Нажмите кнопку просмотра ещё раз.", "No response received. Tap the preview button again.", "Não foi recebida resposta. Volte a tocar no botão de pré-visualização.", "Brak odpowiedzi. Naciśnij ponownie przycisk podglądu.", "Keine Antwort erhalten. Tippen Sie erneut auf die Vorschau-Schaltfläche.", "Geen antwoord ontvangen. Tik opnieuw op de voorbeeldknop."),
    "import_status": ("Перевірити статус", "Проверить статус", "Check status", "Verificar estado", "Sprawdź stan", "Status prüfen", "Status controleren"),
    "import_job": ("Перегляд очікує обробки.", "Просмотр ожидает обработки.", "The preview is queued.", "A pré-visualização está em fila de espera.", "Podgląd oczekuje na przetworzenie.", "Die Vorschau wartet auf Verarbeitung.", "Het voorbeeld staat in de wachtrij."),
    "import_running": ("Готуємо перегляд", "Готовим просмотр", "Preparing preview", "A preparar a pré-visualização", "Przygotowywanie podglądu", "Vorschau wird vorbereitet", "Voorbeeld wordt voorbereid"),
    "import_ready": ("Попередній перегляд підготовлено.", "Предварительный просмотр подготовлен.", "The preview is ready.", "A pré-visualização está pronta.", "Podgląd jest gotowy.", "Die Vorschau ist fertig.", "Het voorbeeld is klaar."),
    "import_failed": ("Не вдалося підготувати перегляд.", "Не удалось подготовить просмотр.", "Could not prepare the preview.", "Não foi possível preparar a pré-visualização.", "Nie udało się przygotować podglądu.", "Die Vorschau konnte nicht vorbereitet werden.", "Het voorbeeld kon niet worden voorbereid."),
    "import_cancelled": ("Підготовку перегляду скасовано.", "Подготовка просмотра отменена.", "Preview preparation was cancelled.", "A preparação da pré-visualização foi cancelada.", "Przygotowanie podglądu anulowano.", "Die Vorschau wurde abgebrochen.", "Het voorbereiden van het voorbeeld is geannuleerd."),
    "import_invalid": ("Перевірте файл і назву аркуша.", "Проверьте файл и название листа.", "Check the file and sheet name.", "Verifique o ficheiro e o nome da folha.", "Sprawdź plik i nazwę arkusza.", "Prüfen Sie die Datei und den Blattnamen.", "Controleer het bestand en de bladnaam."),
    "add_cost_plus": ("Додати ціну з надбавкою", "Добавить цену с наценкой", "Add cost-plus price",
                      "Adicionar preço com margem", "Dodaj cenę z narzutem", "Preis mit Aufschlag hinzufügen", "Prijs met opslag toevoegen"),
    "edit_cost_plus": ("Задати собівартість і надбавку", "Задать себестоимость и наценку", "Set cost and markup",
                       "Definir custo e margem", "Ustaw koszt i narzut", "Kosten und Aufschlag festlegen", "Kostprijs en opslag instellen"),
    "switch_fixed_price": ("Перейти на фіксовану ціну", "Перейти на фиксированную цену", "Switch to fixed price",
                           "Mudar para preço fixo", "Przejdź na cenę stałą", "Zu Festpreis wechseln", "Overschakelen op vaste prijs"),
    "markup_prompt": ("Введіть надбавку у відсотках, наприклад 25.", "Введите наценку в процентах, например 25.",
                      "Enter the markup percentage, for example 25.", "Introduza a margem em percentagem, por exemplo 25.",
                      "Wpisz narzut procentowy, np. 25.", "Geben Sie den prozentualen Aufschlag ein, zum Beispiel 25.",
                      "Voer het opslagpercentage in, bijvoorbeeld 25."),
    "edit_fixed_cost": ("Змінити собівартість", "Изменить себестоимость", "Change internal cost",
                        "Alterar custo interno", "Zmień koszt wewnętrzny", "Interne Kosten ändern", "Interne kostprijs wijzigen"),
    "clear_fixed_cost": ("Очистити собівартість", "Очистить себестоимость", "Clear internal cost",
                         "Limpar custo interno", "Wyczyść koszt wewnętrzny", "Interne Kosten entfernen", "Interne kostprijs wissen"),
    "fixed_cost_prompt": ("Введіть собівартість за одиницю, наприклад 8,50.",
                          "Введите себестоимость за единицу, например 8,50.",
                          "Enter the internal unit cost, for example 8.50.",
                          "Introduza o custo unitário interno, por exemplo 8,50.",
                          "Wpisz wewnętrzny koszt jednostkowy, np. 8,50.",
                          "Geben Sie die internen Stückkosten ein, zum Beispiel 8,50.",
                          "Voer de interne kostprijs per eenheid in, bijvoorbeeld 8,50."),
    "add_fixed_price": ("Додати фіксовану ціну", "Добавить фиксированную цену", "Add fixed price",
                        "Adicionar preço fixo", "Dodaj cenę stałą", "Festpreis hinzufügen", "Vaste prijs toevoegen"),
    "edit_fixed_price": ("Змінити фіксовану ціну", "Изменить фиксированную цену", "Change fixed price",
                         "Alterar preço fixo", "Zmień cenę stałą", "Festpreis ändern", "Vaste prijs wijzigen"),
    "choose_priced_work": ("Оберіть роботу.", "Выберите работу.", "Choose a work item.", "Escolha um trabalho.",
                           "Wybierz pracę.", "Wählen Sie eine Arbeit.", "Kies een werk."),
    "fixed_price_prompt": ("Введіть ціну за одиницю, наприклад 125,50.", "Введите цену за единицу, например 125,50.",
                           "Enter the unit price, for example 125.50.", "Introduza o preço unitário, por exemplo 125,50.",
                           "Wpisz cenę jednostkową, np. 125,50.", "Geben Sie den Einzelpreis ein, zum Beispiel 125,50.",
                           "Voer de eenheidsprijs in, bijvoorbeeld 125,50."),
    "price_saved": ("Ціну збережено.", "Цена сохранена.", "Price saved.", "Preço guardado.",
                    "Zapisano cenę.", "Preis gespeichert.", "Prijs opgeslagen."),
    "price_unchanged": ("Ціна вже має це значення.", "Цена уже имеет это значение.", "The price already has this value.",
                        "O preço já tem este valor.", "Cena ma już tę wartość.",
                        "Der Preis hat bereits diesen Wert.", "De prijs heeft deze waarde al."),
    "price_conflict": ("Ціна змінилась або недоступна. Відкрийте довідник знову.",
                       "Цена изменилась или недоступна. Откройте справочник снова.",
                       "The price changed or is unavailable. Open the price book again.",
                       "O preço foi alterado ou está indisponível. Volte a abrir a tabela de preços.",
                       "Cena zmieniła się lub jest niedostępna. Otwórz cennik ponownie.",
                       "Der Preis wurde geändert oder ist nicht verfügbar. Öffnen Sie die Preisliste erneut.",
                       "De prijs is gewijzigd of niet beschikbaar. Open de prijslijst opnieuw."),
    "price_currency_changed": ("Валюта довідника змінилась. Відкрийте довідник і підтвердьте ціну знову.",
                               "Валюта справочника изменилась. Откройте справочник и подтвердите цену снова.",
                               "The price book currency changed. Reopen the price book and review the price.",
                               "A moeda da tabela de preços mudou. Volte a abrir a tabela e confirme o preço.",
                               "Waluta cennika się zmieniła. Otwórz cennik i potwierdź cenę ponownie.",
                               "Die Währung der Preisliste wurde geändert. Öffnen Sie die Preisliste erneut und prüfen Sie den Preis.",
                               "De valuta van de prijslijst is gewijzigd. Open de prijslijst opnieuw en controleer de prijs."),
    "price_duplicate": ("Ця робота вже має ціну в довіднику. Відкрийте її зі списку цін.",
                        "У этой работы уже есть цена в справочнике. Откройте её из списка цен.",
                        "This work item already has a price. Open it from the price list.",
                        "Este trabalho já tem um preço. Abra-o na lista de preços.",
                        "Ta praca ma już cenę. Otwórz ją z listy cen.",
                        "Für diese Arbeit gibt es bereits einen Preis. Öffnen Sie ihn in der Preisliste.",
                        "Dit werk heeft al een prijs. Open die vanuit de prijslijst."),
    "work_prices": ("Ціни робіт", "Цены работ", "Work prices", "Preços dos trabalhos",
                    "Ceny prac", "Arbeitspreise", "Werkprijzen"),
    "work_prices_empty": ("Цін на роботи ще немає.", "Цен на работы пока нет.", "No work prices yet.",
                          "Ainda não há preços de trabalhos.", "Nie ma jeszcze cen prac.",
                          "Es sind noch keine Arbeitspreise vorhanden.", "Er zijn nog geen werkprijzen."),
    "book_back": ("До довідника", "К справочнику", "Back to price book", "Voltar à tabela de preços",
                  "Wróć do cennika", "Zurück zur Preisliste", "Terug naar prijslijst"),
    "base_sell_price": ("Базова ціна продажу", "Базовая цена продажи", "Base selling price",
                        "Preço base de venda", "Bazowa cena sprzedaży", "Basisverkaufspreis", "Basisverkoopprijs"),
    "work_cost": ("Внутрішня собівартість", "Внутренняя себестоимость", "Internal cost",
                  "Custo interno", "Koszt wewnętrzny", "Interne Kosten", "Interne kostprijs"),
    "work_markup": ("Надбавка", "Наценка", "Markup", "Margem sobre o custo", "Narzut", "Aufschlag", "Opslag"),
    "fixed_sell_price": ("Фіксована ціна продажу", "Фиксированная цена продажи", "Fixed selling price",
                         "Preço fixo de venda", "Stała cena sprzedaży", "Fester Verkaufspreis", "Vaste verkoopprijs"),
    "cost_plus": ("Собівартість + надбавка", "Себестоимость + наценка", "Cost plus markup",
                  "Custo mais margem", "Koszt plus narzut", "Kosten plus Aufschlag", "Kostprijs plus opslag"),
    "book_scope_change": ("Змінити область дії", "Изменить область действия", "Change area",
                          "Alterar área de aplicação", "Zmień obszar obowiązywania",
                          "Geltungsbereich ändern", "Toepassingsgebied wijzigen"),
    "book_create": ("Створити ціновий довідник", "Создать ценовой справочник", "Create price book",
                    "Criar tabela de preços", "Utwórz cennik", "Preisliste anlegen", "Prijslijst maken"),
    "book_region_prompt": ("Введіть назву регіону.", "Введите название региона.", "Enter the region name.",
                           "Introduza o nome da região.", "Wpisz nazwę regionu.",
                           "Geben Sie den Namen der Region ein.", "Voer de naam van de regio in."),
    "book_place_prompt": ("Виберіть варіант або введіть назву для пошуку.",
                          "Выберите вариант или введите название для поиска.",
                          "Choose an option or enter a name to search.",
                          "Escolha uma opção ou introduza um nome para pesquisar.",
                          "Wybierz opcję lub wpisz nazwę, aby wyszukać.",
                          "Wählen Sie eine Option oder geben Sie einen Namen zur Suche ein.",
                          "Kies een optie of voer een naam in om te zoeken."),
    "book_place_empty": ("Нічого не знайдено.", "Ничего не найдено.", "No matches.", "Sem resultados.",
                         "Brak wyników.", "Keine Treffer.", "Geen resultaten."),
    "book_place_clear": ("Скинути пошук", "Сбросить поиск", "Clear search", "Limpar pesquisa",
                         "Wyczyść wyszukiwanie", "Suche zurücksetzen", "Zoekopdracht wissen"),
    "book_currency_change": ("Змінити валюту", "Изменить валюту", "Change currency", "Alterar moeda",
                             "Zmień walutę", "Währung ändern", "Valuta wijzigen"),
    "book_currency_effect": (
        "Числові суми в цьому довіднику залишаться тими самими.",
        "Числовые суммы в этом справочнике останутся прежними.",
        "The numerical amounts in this price book will stay the same.",
        "Os valores numéricos desta tabela de preços mantêm-se.",
        "Kwoty liczbowe w tym cenniku pozostaną bez zmian.",
        "Die Zahlenbeträge in dieser Preisliste bleiben gleich.",
        "De numerieke bedragen in deze prijslijst blijven gelijk.",
    ),
    "book_dates": ("Змінити строк дії", "Изменить срок действия", "Change validity", "Alterar validade",
                   "Zmień ważność", "Gültigkeit ändern", "Geldigheid wijzigen"),
    "book_name_prompt": ("Введіть нову назву довідника.", "Введите новое название справочника.",
                         "Enter the new price book name.", "Introduza o novo nome da tabela de preços.",
                         "Wpisz nową nazwę cennika.", "Geben Sie den neuen Namen der Preisliste ein.",
                         "Voer de nieuwe naam van de prijslijst in."),
    "book_dates_prompt": ("Введіть дві дати через пробіл. Наприклад, 2027-01-01 2027-12-31.",
                          "Введите две даты через пробел. Например, 2027-01-01 2027-12-31.",
                          "Enter two dates separated by a space. Example 2027-01-01 2027-12-31.",
                          "Introduza duas datas separadas por um espaço. Exemplo 2027-01-01 2027-12-31.",
                          "Wpisz dwie daty oddzielone spacją. Przykład 2027-01-01 2027-12-31.",
                          "Geben Sie zwei durch ein Leerzeichen getrennte Daten ein. Beispiel 2027-01-01 2027-12-31.",
                          "Voer twee datums in, gescheiden door een spatie. Voorbeeld 2027-01-01 2027-12-31."),
    "book_review": ("Перевірте зміну довідника.", "Проверьте изменение справочника.", "Review the price book change.",
                    "Reveja a alteração da tabela de preços.", "Sprawdź zmianę cennika.",
                    "Prüfen Sie die Änderung der Preisliste.", "Controleer de wijziging van de prijslijst."),
    "book_saved": ("Довідник збережено.", "Справочник сохранён.", "Price book saved.", "Tabela de preços guardada.",
                   "Zapisano cennik.", "Preisliste gespeichert.", "Prijslijst opgeslagen."),
    "book_unchanged": ("Довідник уже має ці значення.", "У справочника уже эти значения.",
                       "The price book already has these values.", "A tabela de preços já tem estes valores.",
                       "Cennik ma już te wartości.", "Die Preisliste enthält bereits diese Werte.",
                       "De prijslijst heeft deze waarden al."),
    "book_conflict": ("Довідник змінився або недоступний. Відкрийте його зі списку.",
                      "Справочник изменился или недоступен. Откройте его из списка.",
                      "The price book changed or is unavailable. Open it from the list.",
                      "A tabela de preços foi alterada ou está indisponível. Abra-a na lista.",
                      "Cennik został zmieniony lub jest niedostępny. Otwórz go z listy.",
                      "Die Preisliste wurde geändert oder ist nicht verfügbar. Öffnen Sie sie über die Liste.",
                      "De prijslijst is gewijzigd of niet beschikbaar. Open deze vanuit de lijst."),
    "books": ("Цінові довідники", "Ценовые справочники", "Price books", "Tabelas de preços",
              "Cenniki", "Preislisten", "Prijslijsten"),
    "books_empty": ("Цінових довідників ще немає.", "Ценовых справочников пока нет.", "No price books yet.",
                    "Ainda não há tabelas de preços.", "Nie ma jeszcze cenników.",
                    "Es sind noch keine Preislisten vorhanden.", "Er zijn nog geen prijslijsten."),
    "book_currency": ("Валюта", "Валюта", "Currency", "Moeda", "Waluta", "Währung", "Valuta"),
    "book_scope": ("Область дії", "Область действия", "Area", "Área de aplicação",
                   "Obszar obowiązywania", "Geltungsbereich", "Toepassingsgebied"),
    "book_country": ("Країна", "Страна", "Country", "País", "Kraj", "Land", "Land"),
    "book_city": ("Місто", "Город", "City", "Cidade", "Miasto", "Stadt", "Stad"),
    "book_region": ("Регіон", "Регион", "Region", "Região", "Region", "Region", "Regio"),
    "book_period": ("Строк дії", "Срок действия", "Validity", "Validade", "Ważność", "Gültigkeit", "Geldigheid"),
    "book_active": ("Активний", "Активен", "Active", "Ativa", "Aktywny", "Aktiv", "Actief"),
    "book_inactive": ("Неактивний", "Неактивен", "Inactive", "Inativa", "Nieaktywny", "Inaktiv", "Inactief"),

    "create": ("Створити роботу", "Создать работу", "Create work item", "Criar trabalho",
               "Utwórz pracę", "Arbeit anlegen", "Werk aanmaken"),
    "create_name": ("Введіть назву роботи.", "Введите название работы.", "Enter the work item name.",
                    "Introduza o nome do trabalho.", "Wpisz nazwę pracy.",
                    "Geben Sie den Namen der Arbeit ein.", "Voer de naam van het werk in."),
    "create_review": ("Перевірте дані нової роботи.", "Проверьте данные новой работы.",
                      "Review the new work item.", "Reveja os dados do novo trabalho.",
                      "Sprawdź dane nowej pracy.", "Prüfen Sie die Angaben zur neuen Arbeit.",
                      "Controleer de gegevens van het nieuwe werk."),
    "source_language": ("Мова назви", "Язык названия", "Name language", "Idioma do nome",
                        "Język nazwy", "Sprache des Namens", "Taal van de naam"),
    "work_phase_code": ("Технологічний етап", "Технологический этап", "Work phase",
                        "Fase do trabalho", "Etap prac", "Arbeitsphase", "Werkfase"),
    "status_label": ("Статус", "Статус", "Status", "Estado", "Status", "Status", "Status"),
    "title": ("Роботи й прайси", "Работы и прайсы", "Work and pricing", "Trabalhos e preços",
              "Prace i cenniki", "Arbeiten und Preise", "Werk en prijzen"),
    "items": ("Роботи організації", "Работы организации", "Organization work", "Trabalhos da organização",
              "Prace organizacji", "Arbeiten der Organisation", "Werk van de organisatie"),
    "empty": ("Робіт ще немає.", "Работ пока нет.", "No work items yet.", "Ainda não há trabalhos.",
              "Brak prac.", "Noch keine Arbeiten vorhanden.", "Er zijn nog geen werken."),
    "first": ("На початок", "В начало", "First page", "Primeira página", "Pierwsza strona", "Erste Seite", "Eerste pagina"),
    "unit": ("Одиниця", "Единица", "Unit", "Unidade", "Jednostka", "Einheit", "Eenheid"),
    "active": ("Активна", "Активна", "Active", "Ativo", "Aktywna", "Aktiv", "Actief"),
    "inactive": ("Вимкнена", "Отключена", "Inactive", "Inativo", "Nieaktywna", "Inaktiv", "Inactief"),

    "change_unit": ("Змінити одиницю", "Изменить единицу", "Change unit", "Alterar unidade",
                    "Zmień jednostkę", "Einheit ändern", "Eenheid wijzigen"),
    "change_phase": ("Змінити етап", "Изменить этап", "Change phase", "Alterar fase",
                     "Zmień etap", "Phase ändern", "Fase wijzigen"),
    "rename": ("Змінити назву", "Изменить название", "Rename", "Alterar nome",
               "Zmień nazwę", "Umbenennen", "Naam wijzigen"),
    "enable": ("Увімкнути", "Включить", "Enable", "Ativar", "Włącz", "Aktivieren", "Activeren"),
    "disable": ("Вимкнути", "Отключить", "Disable", "Desativar", "Wyłącz", "Deaktivieren", "Deactiveren"),
    "enter_name": (
        "Введіть нову назву мовою оригіналу.",
        "Введите новое название на языке оригинала.",
        "Enter the new name in the original language.",
        "Introduza o novo nome no idioma original.",
        "Wpisz nową nazwę w języku oryginału.",
        "Geben Sie den neuen Namen in der Originalsprache ein.",
        "Voer de nieuwe naam in de oorspronkelijke taal in.",
    ),
    "review": ("Перевірте зміну роботи.", "Проверьте изменение работы.", "Review the work item change.",
               "Reveja a alteração do trabalho.", "Sprawdź zmianę pracy.",
               "Prüfen Sie die Änderung der Arbeit.", "Controleer de wijziging van het werk."),
    "saved": ("Роботу збережено.", "Работа сохранена.", "Work item saved.", "Trabalho guardado.",
              "Zapisano pracę.", "Arbeit gespeichert.", "Werk opgeslagen."),
    "unchanged": ("Робота вже має це значення.", "У работы уже это значение.", "The work item already has this value.",
                  "O trabalho já tem este valor.", "Praca ma już tę wartość.",
                  "Die Arbeit hat bereits diesen Wert.", "Het werk heeft deze waarde al."),
    "conflict": (
        "Робота змінилася. Відкрийте картку знову.",
        "Работа изменилась. Откройте карточку ещё раз.",
        "The work item changed. Open its card again.",
        "O trabalho foi alterado. Volte a abrir a ficha.",
        "Praca została zmieniona. Otwórz kartę ponownie.",
        "Die Arbeit wurde geändert. Öffnen Sie die Karte erneut.",
        "Het werk is gewijzigd. Open de kaart opnieuw.",
    ),
    "original": (
        "Переклад зараз недоступний. Показано назву оригіналу.",
        "Перевод сейчас недоступен. Показано исходное название.",
        "Translation is unavailable. The original name is shown.",
        "A tradução está indisponível. É apresentado o nome original.",
        "Tłumaczenie jest niedostępne. Wyświetlono oryginalną nazwę.",
        "Die Übersetzung ist nicht verfügbar. Der Originalname wird angezeigt.",
        "De vertaling is niet beschikbaar. De oorspronkelijke naam wordt getoond.",
    ),
}


WORDS.update({
    "map_title": ("Комерційні зіставлення", "Коммерческие сопоставления", "Commercial mappings",
                  "Correspondências comerciais", "Mapowania komercyjne", "Kommerzielle Zuordnungen", "Commerciële koppelingen"),
    "map_to_type": ("До виду роботи", "К виду работы", "Back to work type",
                    "Voltar ao tipo de trabalho", "Wróć do rodzaju pracy", "Zurück zur Arbeitsart", "Terug naar werktype"),
    "map_create": ("Додати зіставлення", "Добавить сопоставление", "Add mapping",
                   "Adicionar correspondência", "Dodaj mapowanie", "Zuordnung hinzufügen", "Koppeling toevoegen"),
    "map_empty": ("Для цієї версії зіставлень ще немає.", "Для этой версии сопоставлений пока нет.",
                  "This version has no mappings yet.", "Ainda não há correspondências para esta versão.",
                  "Brak mapowań dla tej wersji.", "Für diese Version gibt es noch keine Zuordnungen.",
                  "Deze versie heeft nog geen koppelingen."),
    "map_choose_target": ("Виберіть комерційну роботу організації.", "Выберите коммерческую работу организации.",
                          "Choose the organization’s commercial work item.", "Escolha o trabalho comercial da organização.",
                          "Wybierz pozycję komercyjną organizacji.", "Wählen Sie die kommerzielle Leistung der Organisation.",
                          "Kies de commerciële werkpost van de organisatie."),
    "map_target_missing": ("Комерційна робота недоступна", "Коммерческая работа недоступна",
                           "Commercial work item unavailable", "Trabalho comercial indisponível",
                           "Pozycja komercyjna niedostępna", "Kommerzielle Leistung nicht verfügbar",
                           "Commerciële werkpost niet beschikbaar"),
    "map_target_inactive": ("Робота неактивна. Виберіть активну роботу.", "Работа неактивна. Выберите активную работу.",
                            "This work item is inactive. Choose an active item.",
                            "O trabalho está inativo. Escolha um trabalho ativo.",
                            "Pozycja jest nieaktywna. Wybierz aktywną pozycję.",
                            "Die Leistung ist inaktiv. Wählen Sie eine aktive Leistung.",
                            "De werkpost is inactief. Kies een actieve werkpost."),
    "map_retry": ("Отримати результат запису", "Получить результат записи", "Retrieve save result",
                  "Obter o resultado da gravação", "Pobierz wynik zapisu",
                  "Speicherergebnis abrufen", "Opslagresultaat ophalen"),
    "map_overlap": ("Період перетинається з іншим активним зіставленням цієї версії.",
                    "Период пересекается с другим активным сопоставлением этой версии.",
                    "The period overlaps another active mapping for this version.",
                    "O período sobrepõe-se a outra correspondência ativa desta versão.",
                    "Okres nakłada się na inne aktywne mapowanie tej wersji.",
                    "Der Zeitraum überschneidet sich mit einer anderen aktiven Zuordnung dieser Version.",
                    "De periode overlapt een andere actieve koppeling voor deze versie."),
    "map_saved": ("Зіставлення збережено.", "Сопоставление сохранено.", "Mapping saved.",
                  "Correspondência guardada.", "Zapisano mapowanie.", "Zuordnung gespeichert.", "Koppeling opgeslagen."),
    "map_valid_from": ("Початок", "Начало", "Starts", "Início", "Początek", "Beginn", "Begin"),
    "map_valid_until": ("Закінчення", "Окончание", "Ends", "Fim", "Koniec", "Ende", "Einde"),
    "map_without_limit": ("Без обмеження", "Без ограничения", "Unlimited",
                          "Sem limite", "Bez ograniczeń", "Ohne Begrenzung", "Zonder limiet"),
    "map_published_types": ("Опубліковані види робіт організації", "Опубликованные виды работ организации",
                            "Published organization work types", "Tipos de trabalho publicados da organização",
                            "Opublikowane rodzaje prac organizacji", "Veröffentlichte Arbeitsarten der Organisation",
                            "Gepubliceerde werktypen van de organisatie"),
})


WORDS.update({
    "map_edit_target": ("Змінити комерційну роботу", "Изменить коммерческую работу", "Change commercial work",
                        "Alterar trabalho comercial", "Zmień pozycję komercyjną", "Kommerzielle Leistung ändern",
                        "Commerciële werkpost wijzigen"),
    "map_enable": ("Активувати", "Активировать", "Activate", "Ativar", "Aktywuj", "Aktivieren", "Activeren"),
    "map_disable": ("Деактивувати", "Деактивировать", "Deactivate", "Desativar", "Dezaktywuj", "Deaktivieren", "Deactiveren"),
    "map_edit_valid_from": ("Змінити початок дії", "Изменить начало действия", "Change start date",
                            "Alterar início", "Zmień początek", "Beginn ändern", "Begindatum wijzigen"),
    "map_edit_valid_until": ("Змінити закінчення дії", "Изменить окончание действия", "Change end date",
                             "Alterar fim", "Zmień koniec", "Ende ändern", "Einddatum wijzigen"),
    "map_date_prompt": ("Введіть дату й час із часовим поясом, наприклад 2026-12-15T09:00:00+01:00.",
                        "Введите дату и время с часовым поясом, например 2026-12-15T09:00:00+01:00.",
                        "Enter date and time with a UTC offset, for example 2026-12-15T09:00:00+01:00.",
                        "Introduza data, hora e fuso horário, por exemplo 2026-12-15T09:00:00+01:00.",
                        "Wpisz datę, godzinę i strefę czasową, np. 2026-12-15T09:00:00+01:00.",
                        "Geben Sie Datum, Uhrzeit und UTC-Versatz ein, z. B. 2026-12-15T09:00:00+01:00.",
                        "Voer datum, tijd en UTC-offset in, bijvoorbeeld 2026-12-15T09:00:00+01:00."),
    "map_clear_date": ("Прибрати обмеження", "Убрать ограничение", "Remove date limit",
                        "Remover limite de data", "Usuń ograniczenie daty", "Datumsgrenze entfernen", "Datumgrens verwijderen"),
    "map_invalid_period": ("Перевірте формат і часовий пояс. Закінчення має бути пізніше за початок.",
                            "Проверьте формат и часовой пояс. Окончание должно быть позже начала.",
                            "Check the format and timezone. The end must be later than the start.",
                            "Verifique o formato e o fuso horário. O fim deve ser posterior ao início.",
                            "Sprawdź format i strefę czasową. Koniec musi być późniejszy niż początek.",
                            "Prüfen Sie Format und Zeitzone. Das Ende muss nach dem Beginn liegen.",
                            "Controleer het formaat en de tijdzone. Het einde moet na het begin liggen."),
    "map_to_mapping": ("До зіставлення", "К сопоставлению", "Back to mapping",
                        "Voltar à correspondência", "Wróć do mapowania", "Zurück zur Zuordnung", "Terug naar koppeling"),
    "map_unchanged": ("Значення вже збережені.", "Значения уже сохранены.", "These values are already saved.",
                      "Os valores já estão guardados.", "Wartości są już zapisane.",
                      "Die Werte sind bereits gespeichert.", "Deze waarden zijn al opgeslagen."),
    "map_stale": ("Зіставлення змінилося. Оновіть картку й повторіть редагування.",
                   "Сопоставление изменилось. Обновите карточку и повторите редактирование.",
                   "The mapping changed. Refresh it before editing again.",
                   "A correspondência mudou. Atualize-a antes de editar novamente.",
                   "Mapowanie zmieniło się. Odśwież je przed ponowną edycją.",
                   "Die Zuordnung wurde geändert. Aktualisieren Sie sie vor der Bearbeitung.",
                   "De koppeling is gewijzigd. Vernieuw deze voordat je opnieuw bewerkt."),
})


WORDS.update({
    'master_settings_title': ('Налаштування виду роботи для організації', 'Настройки вида работы организации', 'Organization settings for this work type', 'Definições da organização para este tipo de trabalho', 'Ustawienia organizacji dla typu pracy', 'Organisationseinstellungen für diesen Arbeitstyp', 'Organisatie-instellingen voor dit werktype'),
    'master_enable': ('Увімкнути', 'Включить', 'Enable', 'Ativar', 'Włącz', 'Aktivieren', 'Inschakelen'),
    'master_disable': ('Вимкнути', 'Отключить', 'Disable', 'Desativar', 'Wyłącz', 'Deaktivieren', 'Uitschakelen'),
    'master_order': ('Порядок показу', 'Порядок показа', 'Display order', 'Ordem de apresentação', 'Kolejność wyświetlania', 'Anzeigereihenfolge', 'Weergavevolgorde'),
    'master_preferred': ('Пріоритетний вид роботи', 'Предпочтительный вид работы', 'Preferred work type', 'Tipo de trabalho preferencial', 'Preferowany typ pracy', 'Bevorzugter Arbeitstyp', 'Voorkeurswerktype'),
    'master_default': ('За замовчуванням', 'По умолчанию', 'Default', 'Predefinição', 'Domyślnie', 'Standard', 'Standaard'),
    'master_yes': ('Так', 'Да', 'Yes', 'Sim', 'Tak', 'Ja', 'Ja'),
    'master_no': ('Ні', 'Нет', 'No', 'Não', 'Nie', 'Nein', 'Nee'),
    'master_order_prompt': ('Введіть цілий номер порядку від −2147483648 до 2147483647.', 'Введите целое число от −2147483648 до 2147483647.', 'Enter an integer between −2147483648 and 2147483647.', 'Introduza um inteiro entre −2147483648 e 2147483647.', 'Wpisz liczbę całkowitą od −2147483648 do 2147483647.', 'Geben Sie eine ganze Zahl von −2147483648 bis 2147483647 ein.', 'Voer een geheel getal in van −2147483648 tot 2147483647.'),
    'master_alias_prompt': ('Введіть назву для своєї організації.', 'Введите название для своей организации.', 'Enter the display name for your organization.', 'Introduza o nome a mostrar na sua organização.', 'Wpisz nazwę wyświetlaną w swojej organizacji.', 'Geben Sie den Anzeigenamen für Ihre Organisation ein.', 'Voer de weergavenaam voor uw organisatie in.'),
    'master_review': ('Перевірте зміни перед збереженням.', 'Проверьте изменения перед сохранением.', 'Review the changes before saving.', 'Verifique as alterações antes de guardar.', 'Sprawdź zmiany przed zapisaniem.', 'Prüfen Sie die Änderungen vor dem Speichern.', 'Controleer de wijzigingen voordat u ze opslaat.'),
    'master_same': ('Це значення вже встановлено.', 'Это значение уже установлено.', 'This value is already set.', 'Este valor já está definido.', 'Ta wartość jest już ustawiona.', 'Dieser Wert ist bereits eingestellt.', 'Deze waarde is al ingesteld.'),
    'master_refresh_write': ('Оновіть список і перевірте, чи збереглася зміна.', 'Обновите список и проверьте, сохранилось ли изменение.', 'Refresh the list to check whether your change was saved.', 'Atualize a lista para confirmar se a alteração foi guardada.', 'Odśwież listę, aby sprawdzić, czy zmiana została zapisana.', 'Aktualisieren Sie die Liste, um zu prüfen, ob die Änderung gespeichert wurde.', 'Vernieuw de lijst om te controleren of de wijziging is opgeslagen.'),
})


WORDS.update({
    "fact_when": ("Умова показу", "Условие показа", "Display condition", "Condição de apresentação",
        "Warunek wyświetlania", "Anzeigebedingung", "Weergavevoorwaarde"),
    "fact_required_if": ("Умова обов’язковості", "Условие обязательности", "Required when",
        "Obrigatório quando", "Warunek obowiązkowości", "Pflichtbedingung", "Verplicht wanneer"),
    "fact_schema": ("Схема перевірки", "Схема проверки", "Validation schema", "Esquema de validação",
        "Schemat walidacji", "Prüfschema", "Validatieschema"),
    "fact_json": ("Надішліть правило у форматі JSON одним повідомленням.",
        "Отправьте правило в формате JSON одним сообщением.", "Send the JSON rule in one message.",
        "Envie a regra JSON numa mensagem.", "Wyślij regułę JSON w jednej wiadomości.",
        "JSON-Regel in einer Nachricht senden.", "Stuur de JSON-regel in één bericht."),
    "fact_clear": ("Прибрати правило", "Убрать правило", "Remove rule", "Remover regra",
        "Usuń regułę", "Regel entfernen", "Regel verwijderen"),
    "fact_prior": ("Попередні параметри", "Предыдущие параметры", "Earlier parameters",
        "Parâmetros anteriores", "Poprzednie parametry", "Frühere Parameter", "Eerdere parameters"),
    "fact_add": ("Додати параметр", "Добавить параметр", "Add parameter", "Adicionar parâmetro",
        "Dodaj parametr", "Parameter hinzufügen", "Parameter toevoegen"),
    "fact_edit": ("Редагувати параметр", "Редактировать параметр", "Edit parameter", "Editar parâmetro",
        "Edytuj parametr", "Parameter bearbeiten", "Parameter bewerken"),
    "fact_label": ("Введіть назву параметра мовою чернетки.", "Введите название параметра на языке черновика.",
        "Enter the parameter name in the draft language.", "Introduza o nome do parâmetro no idioma do rascunho.",
        "Wpisz nazwę parametru w języku szkicu.", "Parameternamen in der Entwurfssprache eingeben.",
        "Voer de parameternaam in de taal van het concept in."),
    "fact_review": ("Перевірити зміни", "Проверить изменения", "Review changes", "Rever alterações",
        "Sprawdź zmiany", "Änderungen prüfen", "Wijzigingen controleren"),
    "fact_invalid": ("Перевірте параметр та залежні умови.", "Проверьте параметр и зависимые условия.",
        "Check the parameter and dependent conditions.", "Verifique o parâmetro e as condições dependentes.",
        "Sprawdź parametr i zależne warunki.", "Parameter und abhängige Bedingungen prüfen.",
        "Controleer de parameter en afhankelijke voorwaarden."),
    "fact_MEASURED": ("Вимірюється", "Измеряется", "Measured", "Medido", "Mierzony", "Gemessen", "Gemeten"),
    "fact_DERIVED": ("Обчислюється", "Вычисляется", "Derived", "Calculado", "Wyliczany", "Berechnet", "Berekend"),
    "fact_PROJECT": ("З об’єкта", "Из объекта", "From project", "Do projeto", "Z projektu", "Aus Projekt", "Uit project"),
    "fact_USER_CONFIRMATION": ("Підтверджує користувач", "Подтверждает пользователь", "User confirmation",
        "Confirmação do utilizador", "Potwierdzenie użytkownika", "Nutzerbestätigung", "Gebruikersbevestiging"),
    "fact_DOCUMENT": ("Документ", "Документ", "Document", "Documento", "Dokument", "Dokument", "Document"),
    "fact_source": ("Джерело", "Источник", "Source", "Origem", "Źródło", "Quelle", "Bron"),
    "fact_show": ("Показувати", "Показывать", "Show", "Mostrar", "Pokaż", "Anzeigen", "Tonen"),
    "fact_always": ("Завжди", "Всегда", "Always", "Sempre", "Zawsze", "Immer", "Altijd"),
    "fact_check": ("Перевірка", "Проверка", "Validation", "Validação", "Walidacja", "Prüfung", "Controle"),
    "fact_set": ("є відповідь", "есть ответ", "answered", "respondido", "udzielono odpowiedzi", "beantwortet", "beantwoord"),
    "fact_all": ("і", "и", "and", "e", "i", "und", "en"),
    "fact_any": ("або", "или", "or", "ou", "lub", "oder", "of"),
})


def tr(key, language):
    if key in ("pending", "retry"):
        return pricing_tr(key, language)
    if key not in WORDS:
        return settings_tr(key, language)
    code = (language or "ru").lower().split("-", 1)[0]
    return WORDS[key][LANGUAGES.index(code if code in LANGUAGES else "ru")]


def fact_condition(rule, labels, language):
    for group in ("all", "any"):
        if group in rule:
            joiner = " " + tr("fact_" + group, language) + " "
            return "(" + joiner.join(fact_condition(child, labels, language) for child in rule[group]) + ")"
    title = labels[rule["question_code"]]
    op = rule["operator"]
    if op == "IS_SET":
        return title + " · " + tr("fact_set", language)
    value = rule["value"]
    if type(value) is bool:
        value = tr("master_yes" if value else "master_no", language)
    elif isinstance(value, list):
        value = ", ".join(tr("master_yes" if v else "master_no", language) if type(v) is bool
                          else str(v) for v in value)
    sign = {"EQ": "=", "NE": "≠", "IN": "∈", "CONTAINS": "∋"}[op]
    return f"{title} {sign} {value}"


WORDS.update({
    key: tuple(labels.split("|"))
    for key, labels in {
        "type_search": "Пошук|Поиск|Search|Pesquisar|Szukaj|Suche|Zoeken",
        "type_search_prompt": "Введіть назву або код виду роботи (до 120 символів).|Введите название или код вида работы (до 120 символов).|Enter a work type name or code (up to 120 characters).|Introduza o nome ou código do tipo de trabalho (até 120 caracteres).|Wpisz nazwę lub kod typu pracy (do 120 znaków).|Geben Sie den Namen oder Code des Arbeitstyps ein (bis zu 120 Zeichen).|Voer de naam of code van het werktype in (maximaal 120 tekens).",
        "type_filter_all": "Усі|Все|All|Todos|Wszystkie|Alle|Alle",
        "type_filter_active": "Активні|Активные|Active|Ativos|Aktywne|Aktiv|Actief",
        "type_filter_inactive": "Неактивні|Неактивные|Inactive|Inativos|Nieaktywne|Inaktiv|Inactief",
        "type_filter_reset": "Скинути фільтри|Сбросить фильтры|Reset filters|Limpar filtros|Wyczyść filtry|Filter zurücksetzen|Filters wissen",
        "type_search_more": "Шукати далі|Искать дальше|Continue search|Continuar pesquisa|Szukaj dalej|Weitersuchen|Verder zoeken",
        "type_search_partial": "На перевірених сторінках збігів немає. Є ще роботи для пошуку.|На проверенных страницах совпадений нет. Есть ещё работы для поиска.|No matches on the pages checked. More work types remain to search.|Sem resultados nas páginas verificadas. Há mais tipos de trabalho para pesquisar.|Brak wyników na sprawdzonych stronach. Pozostały kolejne typy prac do przeszukania.|Keine Treffer auf den geprüften Seiten. Weitere Arbeitstypen können durchsucht werden.|Geen resultaten op de gecontroleerde pagina’s. Er zijn meer werktypen om te doorzoeken.",
        "type_search_empty": "За цими фільтрами видів робіт не знайдено.|По этим фильтрам виды работ не найдены.|No work types match these filters.|Nenhum tipo de trabalho corresponde aos filtros.|Brak typów prac spełniających te kryteria.|Keine Arbeitstypen entsprechen diesen Filtern.|Geen werktypen voldoen aan deze filters.",
    }.items()
})


WORDS.update({
    key: tuple(labels.split("|"))
    for key, labels in {
        "type_filter_phase": "Етап|Этап|Phase|Etapa|Etap|Phase|Fase",
        "type_filter_category": "Категорія|Категория|Category|Categoria|Kategoria|Kategorie|Categorie",
        "type_filter_any_phase": "Усі етапи|Все этапы|All phases|Todas as etapas|Wszystkie etapy|Alle Phasen|Alle fasen",
        "type_filter_any_category": "Усі категорії|Все категории|All categories|Todas as categorias|Wszystkie kategorie|Alle Kategorien|Alle categorieën",
        "type_filter_phase_code": "Ввести код етапу|Ввести код этапа|Enter phase code|Introduzir código da etapa|Wpisz kod etapu|Phasencode eingeben|Fasecode invoeren",
        "type_filter_phase_prompt": "Введіть код етапу, наприклад PAINT_FINISH.|Введите код этапа, например PAINT_FINISH.|Enter a phase code, for example PAINT_FINISH.|Introduza o código da etapa, por exemplo PAINT_FINISH.|Wpisz kod etapu, np. PAINT_FINISH.|Geben Sie den Phasencode ein, z. B. PAINT_FINISH.|Voer de fasecode in, bijvoorbeeld PAINT_FINISH.",
        "type_filter_category_prompt": "Введіть точний код категорії, наприклад FINISHING.|Введите точный код категории, например FINISHING.|Enter the exact category code, for example FINISHING.|Introduza o código exato da categoria, por exemplo FINISHING.|Wpisz dokładny kod kategorii, np. FINISHING.|Geben Sie den genauen Kategoriecode ein, z. B. FINISHING.|Voer de exacte categoriecode in, bijvoorbeeld FINISHING.",
    }.items()
})


WORK_TYPE_CONDITIONS = {
    "fact_info": "Умови застосування|Условия применения|Applicability|Condições de aplicação|Warunki zastosowania|Anwendungsbedingungen|Toepassingsvoorwaarden",
    "type_areas": "Області|Области|Areas|Áreas|Obszary|Bereiche|Gebieden",
    "type_elements": "Елементи|Элементы|Elements|Elementos|Elementy|Elemente|Elementen",
    "type_appearance": "Умова появи|Условие появления|Appearance condition|Condição de apresentação|Warunek wyświetlania|Anzeigebedingung|Weergavevoorwaarde",
    "type_risk": "Конструктивний ризик|Конструктивный риск|Structural risk|Risco estrutural|Ryzyko konstrukcyjne|Tragwerksrisiko|Constructierisico",
    "type_risk_NONE": "Відсутній|Отсутствует|None|Nenhum|Brak|Kein Risiko|Geen",
    "type_risk_POTENTIAL": "Потенційний|Потенциальный|Potential|Potencial|Potencjalne|Potenziell|Mogelijk",
    "type_risk_STRUCTURAL": "Конструктивна робота|Конструктивная работа|Structural work|Trabalho estrutural|Prace konstrukcyjne|Tragwerksarbeiten|Constructiewerk",
    "type_engineer": "Потрібен інженер|Нужен инженер|Engineer required|Engenheiro necessário|Wymagany inżynier|Ingenieur erforderlich|Ingenieur vereist",
    "type_design": "Потрібен проєкт|Нужен проект|Design required|Projeto necessário|Wymagany projekt|Planung erforderlich|Ontwerp vereist",
    "element_WALL": "Стіна|Стена|Wall|Parede|Ściana|Wand|Wand",
    "element_SLAB": "Плита перекриття|Плита перекрытия|Slab|Laje|Płyta stropowa|Deckenplatte|Vloerplaat",
    "element_CEILING": "Стеля|Потолок|Ceiling|Teto|Sufit|Decke|Plafond",
    "element_FLOOR": "Підлога|Пол|Floor|Pavimento|Podłoga|Boden|Vloer",
    "element_WINDOW": "Вікно|Окно|Window|Janela|Okno|Fenster|Raam",
    "element_DOOR": "Двері|Дверь|Door|Porta|Drzwi|Tür|Deur",
    "element_NICHE": "Ніша|Ниша|Niche|Nicho|Nisza|Nische|Nis",
    "element_OPENING": "Проріз|Проём|Opening|Vão|Otwór|Öffnung|Opening",
    "element_ENGINEERING_POINT": "Інженерна точка|Инженерная точка|Service point|Ponto técnico|Punkt instalacyjny|Installationspunkt|Installatiepunt",
    "element_LINEAR_ROUTE": "Лінійна траса|Линейная трасса|Linear route|Percurso linear|Trasa liniowa|Leitungsstrecke|Lineair tracé",
    "element_OTHER": "Інший елемент|Другой элемент|Other element|Outro elemento|Inny element|Anderes Element|Ander element",
}
WORDS.update({key: tuple(value.split("|")) for key, value in WORK_TYPE_CONDITIONS.items()})


def work_type_rule_text(rule, language):
    if rule is None:
        return "—"
    if type(rule) is bool:
        return tr("master_yes" if rule else "master_no", language)
    return json.dumps(rule, ensure_ascii=False, indent=2, allow_nan=False)


def work_type_conditions(result):
    from ui.construction_project_areas import tr as area_tr
    from ui.construction_template_draft_structure import tr as question_tr

    language = result["language"]
    version = result["version"]
    areas = ", ".join(
        area_tr(code, language) for code in version["applicable_area_types"]
    ) or "—"
    elements = ", ".join(
        tr("element_" + code, language) for code in version["applicable_element_types"]
    ) or "—"
    lines = [
        tr("fact_info", language),
        "",
        result.get("localized_name") or version["name"],
        tr("master_version", language) + " " + str(version["version"]),
        phase_text(version["survey_phase_code"], language),
        tr("orgedit_category", language) + ": " + version["category_code"],
        "",
        tr("type_areas", language) + ": " + areas,
        tr("type_elements", language) + ": " + elements,
        tr("type_risk", language) + ": " + tr("type_risk_" + version["structural_risk"], language),
        question_tr("photo_policy", language) + ": " + question_tr(
            "photo_policy_" + version["photo_policy"], language,
        ),
    ]
    for label, field in (
        ("type_engineer", "requires_engineer_rule"),
        ("type_design", "requires_design_rule"),
        ("type_appearance", "appearance_rule"),
    ):
        value = work_type_rule_text(version[field], language)
        lines.append(tr(label, language) + ": " + value)
    return "\n".join(lines)


def fact_text(result, param, unit):
    from ui.construction_template_draft_structure import tr as question_tr

    language = result["language"]
    labels = {row["parameter_code"]: row["label"] for row in result["parameters"]}
    labels.update(result.get("localized_parameters", {}))
    kind = param["value_type"]
    type_name = tr("fact_DOCUMENT", language) if kind == "DOCUMENT" else question_tr(kind, language)
    required = param["required_rule"]
    if type(required) is bool:
        required = tr("master_yes" if required else "master_no", language)
    else:
        required = fact_condition(required, labels, language)
    visible = param["show_if"]
    schema = param["validation_schema"]
    limits = {"minimum": "≥", "maximum": "≤", "exclusiveMinimum": ">", "exclusiveMaximum": "<"}
    if isinstance(schema, dict) and schema and set(schema) <= set(limits):
        check = " · ".join(f"{limits[k]} {v}" for k, v in schema.items())
    elif schema == {} or schema is True:
        check = "—"
    elif schema is False:
        check = tr("master_no", language)
    else:
        check = json.dumps(schema, ensure_ascii=False, indent=2)
    return "\n".join((
        result.get("localized_name") or result["version"]["name"],
        tr("master_version", language) + " " + str(result["version"]["version"]),
        "", labels[param["parameter_code"]], type_name,
        question_tr("unit", language) + ": " + (unit or "—"),
        tr("fact_source", language) + ": " + tr("fact_" + param["source"], language),
        tr("fact_show", language) + ": " + (
            tr("fact_always", language) if visible is None else fact_condition(visible, labels, language)
        ),
        question_tr("required", language) + ": " + required,
        tr("fact_check", language) + ": " + check,
    ))


PHASE_LABELS = {
    code: tuple(labels.split("|"))
    for code, labels in (
        ("DEMOLITION", "Демонтаж|Демонтаж|Demolition|Demolição|Rozbiórka|Abbruch|Sloop"),
        ("PARTITIONS_OPENINGS", "Перегородки й отвори|Перегородки и проёмы|Partitions and openings|Divisórias e vãos|Ścianki i otwory|Trennwände und Öffnungen|Scheidingswanden en openingen"),
        ("CHASING", "Штроблення й підготовка|Штробление и подготовка|Chasing and preparation|Roços e preparação|Bruzdy i przygotowanie|Schlitze und Vorbereitung|Sleuven en voorbereiding"),
        ("ROUGH_ELECTRICAL", "Чорнова електрика|Черновая электрика|Electrical rough-in|Pré-instalação elétrica|Wstępna instalacja elektryczna|Elektro-Rohinstallation|Elektrische voorinstallatie"),
        ("ROUGH_WATER", "Чорнове водопостачання|Черновое водоснабжение|Water supply rough-in|Pré-instalação de água|Wstępna instalacja wodna|Wasser-Rohinstallation|Voorinstallatie water"),
        ("ROUGH_DRAINAGE", "Чорнова каналізація|Черновая канализация|Drainage rough-in|Pré-instalação de esgotos|Wstępna instalacja kanalizacyjna|Abwasser-Rohinstallation|Voorinstallatie afvoer"),
        ("HVAC_VENTILATION", "Кондиціонування й вентиляція|Кондиционирование и вентиляция|Air conditioning and ventilation|Climatização e ventilação|Klimatyzacja i wentylacja|Klimatisierung und Lüftung|Airconditioning en ventilatie"),
        ("PLASTER_PREP", "Штукатурка й підготовка|Штукатурка и подготовка|Plastering and preparation|Reboco e preparação|Tynkowanie i przygotowanie|Putz und Vorbereitung|Stucwerk en voorbereiding"),
        ("WATERPROOFING", "Гідроізоляція|Гидроизоляция|Waterproofing|Impermeabilização|Hydroizolacja|Abdichtung|Waterdichting"),
        ("SCREED_LEVELING", "Стяжка й вирівнювання підлоги|Стяжка и выравнивание полов|Screed and floor leveling|Betonilha e nivelamento|Wylewka i wyrównanie podłogi|Estrich und Bodenausgleich|Dekvloer en egalisatie"),
        ("TILING_STONE", "Плитка й камінь|Плитка и камень|Tiling and stone|Azulejos e pedra|Płytki i kamień|Fliesen und Stein|Tegels en natuursteen"),
        ("PUTTY_PRIMER", "Шпаклювання й ґрунтування|Шпаклёвка и грунтовка|Filling and priming|Betumagem e primário|Szpachlowanie i gruntowanie|Spachteln und Grundieren|Plamuren en gronden"),
        ("PAINT_FINISH", "Фарбування й декоративні шари|Покраска и декоративные слои|Painting and decorative finishes|Pintura e acabamentos decorativos|Malowanie i wykończenia dekoracyjne|Anstrich und dekorative Beschichtung|Schilderwerk en decoratieve afwerking"),
        ("FINISH_FLOOR", "Чистова підлога|Чистовые напольные покрытия|Finished flooring|Pavimento final|Wykończenie podłóg|Fertigbodenbeläge|Vloerafwerking"),
        ("DOORS_WINDOWS", "Двері, вікна й укоси|Двери, окна и откосы|Doors, windows and reveals|Portas, janelas e ombreiras|Drzwi, okna i ościeża|Türen, Fenster und Laibungen|Deuren, ramen en dagkanten"),
        ("FINISH_ELECTRICAL", "Чистова електрика|Чистовая электрика|Electrical finish|Acabamento elétrico|Montaż osprzętu elektrycznego|Elektro-Endmontage|Afmontage elektra"),
        ("FINISH_PLUMBING", "Сантехніка й чистове підключення|Сантехника и чистовое подключение|Plumbing fixtures and connections|Louças sanitárias e ligações|Montaż i podłączenie armatury|Sanitär-Endmontage|Afmontage sanitair"),
        ("EQUIPMENT_FURNITURE", "Обладнання й меблі|Оборудование и мебель|Equipment and furniture|Equipamentos e mobiliário|Wyposażenie i meble|Geräte und Möbel|Apparatuur en meubels"),
        ("FINAL_SEALING", "Фінальне ущільнення й стики|Финальная герметизация и стыки|Final sealing and joints|Vedação final e juntas|Końcowe uszczelnianie i spoiny|Abdichtung und Fugen zum Abschluss|Eindafdichting en voegen"),
        ("CLEANING_WASTE", "Прибирання й вивезення сміття|Уборка и вывоз мусора|Cleaning and waste removal|Limpeza e remoção de resíduos|Sprzątanie i wywóz odpadów|Reinigung und Abfallentsorgung|Schoonmaak en afvalafvoer"),
    )
}


def phase_text(code, language):
    locale = (language or "ru").lower().split("-", 1)[0]
    return PHASE_LABELS[code][LANGUAGES.index(locale if locale in LANGUAGES else "ru")]

PREVIEW_ACTION_LABELS = {
    "CREATE": "preview_create", "UPDATE": "preview_update",
    "UNCHANGED": "preview_unchanged", "INVALID": "preview_invalid",
}
PREVIEW_ISSUE_LABELS = {
    "DUPLICATE_WORK_ITEM": "preview_duplicate", "UNIT_MISMATCH": "preview_unit",
    "WORK_ITEM_NOT_FOUND": "preview_missing_work", "PRICE_REQUIRED": "preview_no_price",
    "INVALID_PRICE": "preview_bad_price", "COST_PLUS_PRICE": "preview_cost_plus",
}


def preview_amount(value, currency):
    text = str(value)
    if len(text) > 72:
        text = text[:71] + "…"
    return f"{text} {currency}"


def import_preview_text(preview, *, offset, limit, language):
    counts = Counter(entry.action for entry in preview.rows)
    lines = [f"{tr(label, language)}: {counts[action]}" for action, label in PREVIEW_ACTION_LABELS.items()]
    for issue in ("DUPLICATE_WORK_ITEM", "UNIT_MISMATCH"):
        count = sum(issue in entry.issues for entry in preview.rows)
        lines.append(f"{tr(PREVIEW_ISSUE_LABELS[issue], language)}: {count}")
    lines.append("")
    if not preview.rows:
        lines.append(tr("preview_empty", language))
    for entry in preview.rows[offset:offset + limit]:
        row = entry.row
        label = tr(PREVIEW_ACTION_LABELS[entry.action], language)
        detail = f"№ {row.number} · {label}"
        if entry.issues:
            labels = dict.fromkeys(PREVIEW_ISSUE_LABELS.get(issue, "preview_invalid") for issue in entry.issues)
            detail += " · " + ", ".join(tr(key, language) for key in labels)
        else:
            currency = preview.book.currency
            amount = preview_amount(row.amount, currency)
            if entry.action == "UPDATE":
                amount = preview_amount(entry.current_price.base_sell_price, currency) + " → " + amount
            detail += " · " + amount
            if row.unit_code:
                detail += " · " + escape(row.unit_code[:24])
        lines.append(detail)
    return "\n".join(lines)

# CON_039H_TELEGRAM_BASE_MAPPINGS_V1

# CON_039H_TELEGRAM_BASE_MAPPING_EDITS_V1

# CON_039F_TELEGRAM_MASTER_PREFERENCES_V1
