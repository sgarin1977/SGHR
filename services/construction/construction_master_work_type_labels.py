"""Ukrainian publication labels for the initial Russian master work type versions."""

UK_V1 = {
    "FLOOR_COVERING_REMOVAL": (
        "Демонтаж чистового напольного покрытия", "Демонтаж чистового покриття підлоги",
        {
            "COVERING_TYPE": ("Тип демонтируемого покрытия", "Тип покриття, що демонтується"),
            "AREA": ("Площадь демонтажа", "Площа демонтажу"),
            "WASTE_REMOVAL_REQUIRED": ("Требуется вывоз мусора", "Потрібне вивезення сміття"),
        },
    ),
    "FLOOR_LEVELING": (
        "Выравнивание пола / стяжка", "Вирівнювання підлоги / стяжка",
        {
            "AREA": ("Площадь пола", "Площа підлоги"),
            "AVERAGE_LAYER_THICKNESS": ("Фактическая средняя толщина слоя", "Фактична середня товщина шару"),
        },
    ),
    "FLOOR_SKIRTING_INSTALLATION": (
        "Монтаж напольного плинтуса", "Монтаж підлогового плінтуса",
        {"LENGTH": ("Длина плинтуса", "Довжина плінтуса")},
    ),
    "FLOOR_SURFACE_WATERPROOFING": (
        "Гидроизоляция плоскости пола", "Гідроізоляція поверхні підлоги",
        {
            "AREA": ("Площадь гидроизоляции пола", "Площа гідроізоляції підлоги"),
            "SYSTEM_NAME": ("Выбранная система гидроизоляции", "Вибрана система гідроізоляції"),
        },
    ),
    "FLOOR_TILE_INSTALLATION": (
        "Укладка напольной плитки", "Укладання підлогової плитки",
        {
            "AREA": ("Площадь укладки плитки", "Площа укладання плитки"),
            "TILE_FORMAT": ("Формат плитки", "Формат плитки"),
        },
    ),
    "LAMINATE_FLOOR_INSTALLATION": (
        "Укладка ламината", "Укладання ламінату",
        {"AREA": ("Рабочая площадь укладки ламината", "Робоча площа укладання ламінату")},
    ),
    "WALL_PAINTING": (
        "Покраска стен", "Фарбування стін",
        {
            "AREA": ("Площадь покраски", "Площа фарбування"),
            "COATING_TYPE": ("Тип покрытия", "Тип покриття"),
            "COLOR_COUNT": ("Количество цветов", "Кількість кольорів"),
            "MATCH_EXISTING_COLOR": ("Нужен подбор существующего цвета", "Потрібно підібрати наявний колір"),
        },
    ),
    "WALL_PLASTERING": (
        "Штукатурка стен", "Штукатурення стін",
        {
            "AREA": ("Площадь оштукатуривания", "Площа штукатурення"),
            "LAYER_THICKNESS": ("Фактическая толщина слоя штукатурки", "Фактична товщина шару штукатурки"),
        },
    ),
    "WALL_PRIMING": (
        "Грунтование стен", "Ґрунтування стін",
        {"AREA": ("Площадь грунтования", "Площа ґрунтування")},
    ),
    "WALL_PUTTY_LOCAL": (
        "Локальное шпаклевание стен", "Локальне шпаклювання стін",
        {"AREA": ("Площадь локального шпаклевания", "Площа локального шпаклювання")},
    ),
}


def ukrainian_master_work_type_labels(version, parameters=()):
    if version.version != 1 or version.source_language != "ru":
        return None
    entry = UK_V1.get(version.code)
    if entry is None or entry[0] != version.name:
        return None
    _, name, parameter_sources = entry
    labels = {}
    for parameter in parameters:
        pair = parameter_sources.get(parameter.parameter_code)
        if pair is not None and pair[0] == parameter.label:
            labels[parameter.parameter_code] = pair[1]
    return {"name": name, "parameters": labels}
