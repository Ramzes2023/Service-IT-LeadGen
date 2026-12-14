"""Offline classifier parity for four authenticated Dec 2 B2B subjects.
Classification is service fit only, never execution geography or write approval.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from leadpilot.b2b_email_opportunity_bridge import classify_services

CASES = [
    ("Копия «Закупка IT оборудования по заявкам на объект Москва»", ["SERVERS"]),
    ("Сервисное (покопийное) обслуживание печатающего оборудования", ["IT_SUPPORT"]),
    ("Выбор исполнителя по предоставлению услуги по развертыванию и поддержке программного обеспечения CDP-платформы на период", ["IT_SUPPORT"]),
    ("Приобретение системы ленточного хранения данных в соответствие с ПРИЛОЖЕНИЕМ № 1", ["SERVERS"]),
    ("Поставка мониторов", ["SERVERS"]),
    ("Мониторинг рынка строительных материалов", []),
    ("МОНИТОРИНГ РЫНКА: Комплексная система автоматизации и роботизации дарксторов компании Х5 (технология Shelf to Person).", []),
    ("Закупка промышленного оборудования", []),
    ("Покопийное обслуживание договоров", []),
    ("Развертывание и поддержка программного обеспечения кадровой платформы", []),
    ("Приобретение системы ленточного хранения багажа", []),
    ("Поставка IT-оборудования", ["SERVERS"]),
    ("Покопийное обслуживание печатающего оборудования", ["IT_SUPPORT"]),
    ("Приобретение лицензии Microsoft Teams", ["LICENSES"]),
    ("Резервное облако", ["CLOUD"]),
    ('Apple MacBook Air 13" M5/ 16GB/ 512GB SSD для Х5', ["SERVERS"]),
    ("Запрос предложений на поставку планшетов для собственных нужд", ["SERVERS"]),
    ("Запрос предложений на поставку ПК+рабочее место для собственных нужд", ["SERVERS"]),
    ("Оказание услуг по предоставлению подписки на сервис ChatGPT 6.2", ["LICENSES"]),
    ("Поиск поставщика услуг по электронному документообороту с Росреестром", ["KKT_EDO"]),
    ("Закупка ПКМ для строительства", []),
    ("Подписка на журнал о ChatGPT", []),
    ("Методологическое и нормативное сопровождение справочника номенклатуры", []),
    ('Оказание услуг по адаптации и сопровождению экземпляров Систем "КонсультантПлюс" на основе специального лицензионного сервисного программного обеспечения', ["LICENSES"]),
    ("RFP_ поставка ИПС «Консультант Плюс».", ["LICENSES"]),
    ("Сопровождение консультантов по вопросам персонала", []),
    ("Статья о КонсультантПлюс и трудовом законодательстве", []),
    ("Поставка КонсультантПлюсX", []),
    ("ЗнЗ-26-4528 ПАК ViPNet Coordinator", ["SERVERS"]),
    ("ПАК ViPNet Coordinator.", ["SERVERS"]),
    ("Вакансия инженера ViPNet Coordinator", []),
    # Authenticated Dec 7 evening digest; no location or CRM approval implied.
    ("Выбор поставщика услуг по сервисной поддержке серверного оборудования", ["IT_SUPPORT", "SERVERS"]),
    ("Платформа развития сотрудников на основе навыков (skills-based learning)", []),
    ("Лицензии и сертификаты ТП ПО InfoWatch", ["LICENSES"]),
    ("Лицензии и сертификаты ТП ПО InfoWatchX", []),
    ("Сертификаты обучения InfoWatch", []),
    ("ПАК ViPNet CoordinatorX", []),
    # Authenticated Dec 8 invitation 4711087; category only, no write approval.
    ("Поставка сертификата на консультационные услуги SAP BASIS; на техническую поддержку SUSE Linux Enterprise Server for SAP", ["IT_SUPPORT"]),
    ("Оказание консультационных услуг SAP BASIS", ["IT_SUPPORT"]),
    ("Техническая поддержка SUSE Linux Enterprise Server", ["IT_SUPPORT"]),
    ("Сертификат обучения SAP BASIS", []),
    ("Консультационные услуги SAP BASISX", []),
    ("Техническая поддержка SUSE Linux Enterprise ServerX", []),
    ("Закупка Checkpoint", []),
    ("Закупка IT оборудования по заявкам 9577 9587 9598 9614 9623 9675 на объект Москва ул Новохохловская 89с3»", ["SERVERS"]),
    # Authenticated Dec 8 16:01 digest, service fit only.
    ("Мониторинг рынка. Техническое обслуживание печатного оборудования в офисах АО Логика Молока", ["IT_SUPPORT"]),
    ("Право заключения договора оказания услуг по технической поддержке программы для ЭВМ Pilot-BIM", ["IT_SUPPORT"]),
    ("Мониторинг рынка. Внедрение ПО для централизованного управления и контроля печати, копирования и сканирования для офисов АО Логика молока", ["INTEGRATION"]),
    ("Техническое обслуживание печатного оборудования на производстве", []),
    ("Техническая поддержка программы для ЭВМ Pilot-BIMX", []),
    ("Обучение работе с программой для ЭВМ Pilot-BIM", []),
    ("Внедрение ПО для централизованного управления и контроля печати документов", []),
]
SCRIPT = Path(__file__).resolve().parents[1] / "integrations/apps_script/Code.gs"


@pytest.mark.parametrize(("title", "expected"), CASES)
def test_dec02_python_candidate_fit(title, expected):
    assert classify_services(title) == expected


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js unavailable")
def test_dec02_apps_script_candidate_fit():
    js = """
const fs = require('fs');
const vm = require('vm');
const ctx = {console};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), ctx);
process.stdout.write(JSON.stringify(JSON.parse(process.argv[2]).map(t => ctx.classifyServices_(t))));
"""
    result = subprocess.run(
        ["node", "-e", js, str(SCRIPT),
         json.dumps([title for title, _ in CASES], ensure_ascii=False)],
        capture_output=True, text=True, timeout=15, check=True,
    )
    assert json.loads(result.stdout) == [expected for _, expected in CASES]
