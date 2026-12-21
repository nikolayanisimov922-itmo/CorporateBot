"""Общий справочник сотрудников для корпоративного бота и бота встреч (meetbot).

Раньше список лежал в app/asana_assistant.py (PEOPLE). Корпоративный бот берёт отсюда
ровно тех же 13 человек в том же порядке (`corporate_asana=True`), поэтому кнопки
«✅ Asana: задачи» у него не меняются. Руководители и сотрудники, нужные только боту
встреч (Иван, Александр, Ольга, Андрей), помечены `corporate_asana=False`.

aliases — как человека могут назвать на встрече (для сопоставления исполнителя из
транскрипта). personal_project_gid — личный проект из портфеля «Планерки
топ-менеджмента» в Asana (сверено командой /people в боте встреч 21.12.2026;
для Евы — «Eva M. Tasks», в портфеле есть ещё «Eva Z. Tasks»).
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Person:
    key: str
    name: str  # как показываем в боте
    tg_id: int | None
    asana_gid: str | None = None
    asana_name: str = ""  # как ищем в Asana, если gid неизвестен
    email: str = ""  # почта в профиле Asana — самый надёжный способ найти человека
    aliases: tuple[str, ...] = ()  # варианты имени: уменьшительные, фамилия, латиница
    personal_project_gid: str = ""  # личный проект из «Планерки топ-менеджмента»
    corporate_asana: bool = True  # показывать в «✅ Asana: задачи» корпоративного бота

    @property
    def name_en(self) -> str:
        return NAMES_EN.get(self.key, self.name)

    @property
    def label(self) -> str:
        """Кнопка: «Владимир / Vladimir» (для May — просто May)."""
        return self.name if self.name == self.name_en else f"{self.name} / {self.name_en}"

    @property
    def gen(self) -> str:
        """Имя в родительном падеже: «по запросу Владимира», «проекты Полины»."""
        return NAMES_GEN.get(self.key, self.name)


ALL_PEOPLE: list[Person] = [
    Person("ansiya", "Ансия", 8994305053, asana_name="Ansiya", email="yerimbetova.a@ivanogienko.work",
           aliases=("Ансия", "Ansiya", "Еримбетова", "Yerimbetova")),
    Person("alena", "Алена", 778023971, "1208244167441892", "Alena Lykova", email="lykova.a@ivanogienko.work",
           aliases=("Алена", "Алёна", "Alena", "Alyona", "Лыкова", "Lykova")),
    Person("alina", "Алина", 424600546, asana_name="Alina Mariasova", email="mariasova.a@ivanogienko.work",
           aliases=("Алина", "Alina", "Марясова", "Мариасова", "Mariasova")),
    Person("ayana", "Аяна", 955091319, asana_name="Ayana Mukanova", email="mukanova.a@ivanogienko.work",
           aliases=("Аяна", "Ayana", "Муканова", "Mukanova"),
           personal_project_gid="1216756685383983"),
    Person("eva", "Ева", 237635470, asana_name="Eva Muhitdinova", email="muhitdinova.e@ivanogienko.work",
           aliases=("Ева", "Eva", "Мухитдинова", "Muhitdinova"),
           personal_project_gid="1217105774895961"),
    Person("ilya", "Илья", 1407517553, asana_name="Ilia Sveshnikov", email="sveshnikov.i@ivanogienko.work",
           aliases=("Илья", "Ilya", "Ilia", "Свешников", "Sveshnikov"),
           personal_project_gid="1216446095759966"),
    Person("may", "May", 5273237456, asana_name="May Magdy", email="magdy.m@ivanogienko.work",
           aliases=("May", "Мэй", "Мей", "Magdy", "Магди")),
    Person("meerim", "Меерим", 439523912, asana_name="Meerim", email="paizidin.m@ivanogienko.work",
           aliases=("Меерим", "Meerim", "Пайзидин", "Paizidin")),
    Person("mohammed", "Мохамед", 6370846393, "1213805016779162", "Mohammed Baroudi",
           email="baroudi.m@ivanogienko.work",
           aliases=("Мохамед", "Мохаммед", "Мухаммед", "Mohammed", "Mohamed", "Baroudi", "Баруди")),
    Person("omar", "Омар", 7744946171, asana_name="Omar Alrawi", email="alrawi.o@ivanogienko.work",
           aliases=("Омар", "Omar", "Alrawi", "Альрави")),
    Person("polina", "Полина", 465909302, asana_name="Polina Zhikhareva", email="zhikhareva.p@ivanogienko.work",
           aliases=("Полина", "Поля", "Polina", "Жихарева", "Zhikhareva"),
           personal_project_gid="1216747195905674"),
    Person("tatiana", "Татьяна", 678564142, "1213526104882513", "Tatiana Bachynska",
           email="bachynska.t@ivanogienko.work",
           aliases=("Татьяна", "Таня", "Tatiana", "Tatyana", "Бачинская", "Bachynska"),
           personal_project_gid="1216705931008026"),
    Person("vladimir", "Владимир", 744858245, "1213804681118398", "Vladimir Belkanov",
           email="belkanov.v@ivanogienko.work",
           aliases=("Владимир", "Вова", "Володя", "Vladimir", "Белканов", "Belkanov")),
    # --- только для бота встреч -------------------------------------------------------------
    Person("ivan", "Иван", 388030123, asana_name="Ivan Ogienko", email="io@ivanogienko.work",
           aliases=("Иван", "Ваня", "Ivan", "Огиенко", "Ogienko"), corporate_asana=False),
    Person("alexander", "Александр", 578077332, "1208243843342150", asana_name="Aleksandr Studinikin", email="as@ivanogienko.work",
           aliases=("Александр", "Саша", "Алекс", "Aleksandr", "Alexander", "Sasha", "Студиникин", "Studinikin"),
           personal_project_gid="1217548210800947", corporate_asana=False),
    Person("olga", "Ольга", 1102883850, "1213964505585586", asana_name="Olga Novikova", email="novikova.o@ivanogienko.work",
           aliases=("Ольга", "Оля", "Olga", "Новикова", "Novikova"), corporate_asana=False),
    Person("andrey", "Андрей", 14141002, "1220565076301849", asana_name="Andrey Kruglov", email="kruglov.a@ivanogienko.work",
           aliases=("Андрей", "Andrey", "Andrei", "Круглов", "Kruglov"), personal_project_gid="1220566057398976", corporate_asana=False),
]

NAMES_EN = {'ansiya': 'Ansiya', 'alena': 'Alena', 'alina': 'Alina', 'ayana': 'Ayana', 'eva': 'Eva', 'ilya': 'Ilya', 'may': 'May', 'meerim': 'Meerim', 'mohammed': 'Mohammed', 'omar': 'Omar', 'polina': 'Polina', 'tatiana': 'Tatiana', 'vladimir': 'Vladimir',
            'ivan': 'Ivan', 'alexander': 'Aleksandr', 'olga': 'Olga', 'andrey': 'Andrey'}
NAMES_GEN = {'ansiya': 'Ансии', 'alena': 'Алены', 'alina': 'Алины', 'ayana': 'Аяны', 'eva': 'Евы', 'ilya': 'Ильи', 'may': 'May', 'meerim': 'Меерим', 'mohammed': 'Мохамеда', 'omar': 'Омара', 'polina': 'Полины', 'tatiana': 'Татьяны', 'vladimir': 'Владимира',
             'ivan': 'Ивана', 'alexander': 'Александра', 'olga': 'Ольги', 'andrey': 'Андрея'}

ALL_BY_KEY = {p.key: p for p in ALL_PEOPLE}


def corporate_people() -> list[Person]:
    """Список для «✅ Asana: задачи» корпоративного бота — как было до выноса."""
    return [p for p in ALL_PEOPLE if p.corporate_asana]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").casefold().replace("ё", "е")).strip()


def match_people(raw: str) -> list[Person]:
    """Кого могли иметь в виду под «raw» («Полина», «Polina Zhikhareva», «Поле»).

    Ищем вариант имени целым словом; для русских падежей допускаем другое окончание
    («Полине», «Аяну»): слово длиной от 4 букв, совпадает всё, кроме последних 1–2.
    Возвращает всех подходящих — если больше одного, исполнителя выбирают кнопками.
    """
    words = re.findall(r"[a-zа-я]+", _norm(raw))
    if not words:
        return []
    exact, fuzzy = [], []
    for p in ALL_PEOPLE:
        variants = {_norm(a) for a in p.aliases} | {_norm(p.name), p.key}
        if any(w in variants for w in words):
            exact.append(p)
        elif any(_case_form(w, v) for w in words for v in variants):
            fuzzy.append(p)
    return exact or fuzzy


def _case_form(word: str, variant: str) -> bool:
    """«полине» ~ «полина», «аяну» ~ «аяна», «ивану» ~ «иван»."""
    if len(variant) < 4 or len(word) < 4 or not re.fullmatch(r"[а-я]+", variant):
        return False
    stem = variant[:-1] if variant[-1] in "аяыиоеуйь" else variant
    return word.startswith(stem) and len(word) - len(stem) <= 2


def match_person(raw: str) -> Person | None:
    """Ровно один подходящий человек — или None (не нашли или неоднозначно)."""
    hits = match_people(raw)
    return hits[0] if len(hits) == 1 else None
