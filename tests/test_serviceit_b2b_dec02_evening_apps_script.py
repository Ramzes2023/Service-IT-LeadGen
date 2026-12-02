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
    ("Закупка промышленного оборудования", []),
    ("Покопийное обслуживание договоров", []),
    ("Развертывание и поддержка программного обеспечения кадровой платформы", []),
    ("Приобретение системы ленточного хранения багажа", []),
    ("Поставка IT-оборудования", ["SERVERS"]),
    ("Покопийное обслуживание печатающего оборудования", ["IT_SUPPORT"]),
    ("Приобретение лицензии Microsoft Teams", ["LICENSES"]),
    ("Резервное облако", ["CLOUD"]),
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
