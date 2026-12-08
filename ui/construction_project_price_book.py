"""Localized Telegram labels for a project's price book."""
from ui.construction_stage2_settings import LANGUAGES, tr as standard

LABELS = {
    "title": "Прайсбук об’єкта|Справочник цен объекта|Project price book|Tabela de preços do projeto|Cennik projektu|Projektpreisliste|Prijslijst van project",
    "current": "Поточний прайсбук:|Текущий справочник:|Current price book:|Tabela de preços atual:|Obecny cennik:|Aktuelle Preisliste:|Huidige prijslijst:",
    "selected": "Вибрано|Выбран|Selected|Selecionada|Wybrany|Ausgewählt|Geselecteerd",
    "unset": "Не вибрано|Не выбран|Not selected|Por selecionar|Nie wybrano|Nicht ausgewählt|Niet geselecteerd",
    "recommended": "Рекомендовані за географією|Рекомендованные по географии|Recommended by location|Recomendadas por localização|Polecane według lokalizacji|Nach Standort empfohlen|Aanbevolen op locatie",
    "manual": "Вибрати з прайсбуків організації|Выбрать из справочников организации|Choose from organization price books|Escolher da organização|Wybierz z cenników organizacji|Aus Organisationspreislisten wählen|Kies uit prijslijsten van de organisatie",
    "no_recommendations": "Рекомендованих прайсбуків немає.|Рекомендованных справочников нет.|No recommended price books.|Sem tabelas recomendadas.|Brak polecanych cenników.|Keine empfohlenen Preislisten.|Geen aanbevolen prijslijsten.",
    "empty_page": "На цій сторінці немає відповідних прайсбуків.|На этой странице нет подходящих справочников.|No matching price books on this page.|Sem tabelas compatíveis nesta página.|Brak pasujących cenników na tej stronie.|Keine passenden Preislisten auf dieser Seite.|Geen passende prijslijsten op deze pagina.",
    "project": "До об’єкта|К объекту|Back to project|Voltar ao projeto|Wróć do projektu|Zurück zum Projekt|Terug naar project",
    "review": "Зберегти цей прайсбук для об’єкта?|Сохранить этот справочник для объекта?|Save this price book for the project?|Guardar esta tabela para o projeto?|Zapisać ten cennik dla projektu?|Diese Preisliste für das Projekt speichern?|Deze prijslijst opslaan voor het project?",
    "save": "Зберегти прайсбук|Сохранить справочник|Save price book|Guardar tabela|Zapisz cennik|Preisliste speichern|Prijslijst opslaan",
    "saved": "Прайсбук об’єкта збережено.|Справочник цен объекта сохранён.|Project price book saved.|Tabela de preços do projeto guardada.|Cennik projektu zapisano.|Projektpreisliste gespeichert.|Prijslijst van project opgeslagen.",
    "conflict": "Дані об’єкта змінилися. Оновіть список і виберіть прайсбук знову.|Данные объекта изменились. Обновите список и выберите справочник снова.|The project changed. Refresh and choose a price book again.|O projeto mudou. Atualize e escolha novamente.|Projekt się zmienił. Odśwież listę i wybierz cennik ponownie.|Das Projekt wurde geändert. Aktualisieren Sie die Liste und wählen Sie erneut.|Het project is gewijzigd. Vernieuw en kies opnieuw.",
    "refresh": "Оновити прайсбуки|Обновить справочники|Refresh price books|Atualizar tabelas|Odśwież cenniki|Preislisten aktualisieren|Prijslijsten vernieuwen",
    "unavailable": "Не вдалося отримати дані. Оновіть, щоб перевірити поточний прайсбук.|Не удалось получить данные. Обновите, чтобы проверить текущий справочник.|Could not retrieve data. Refresh to check the current price book.|Não foi possível obter os dados. Atualize para verificar a tabela atual.|Nie udało się pobrać danych. Odśwież, aby sprawdzić obecny cennik.|Daten konnten nicht abgerufen werden. Aktualisieren Sie die aktuelle Preisliste.|Gegevens konden niet worden opgehaald. Vernieuw om de huidige prijslijst te controleren.",
    "CITY": "місто|город|city|cidade|miasto|Stadt|stad",
    "REGION": "регіон|регион|region|região|region|Region|regio",
    "COUNTRY": "країна|страна|country|país|kraj|Land|land",
}


def tr(key, language):
    words = LABELS.get(key)
    if words is None:
        return standard(key, language)
    code = (language or "ru").lower().split("-", 1)[0]
    return words.split("|")[LANGUAGES.index(code if code in LANGUAGES else "ru")]


def book_label(item, language, *, limit=52):
    label = f"{item['name'][:limit]} · {item['currency']}"
    match = item.get("geographic_match")
    return label if match is None else label + " · " + tr(match, language)
