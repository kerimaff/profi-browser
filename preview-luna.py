"""Preview an OpenAI-generated first response for a fictional order."""
import os
from getpass import getpass
from time import monotonic

from dialogue import classify_luna

SCHEMA = {
    "type": "object",
    "properties": {"help": {"type": "string"}},
    "required": ["help"],
}


if __name__ == "__main__":
    key = os.environ.get("OPENAI_API_KEY") or getpass("Ключ OpenAI: ").strip()
    if not key.startswith("sk-") or len(key) < 30 or "..." in key or "…" in key:
        raise SystemExit("Вставь полный секретный ключ из окна создания.")
    os.environ["OPENAI_API_KEY"] = key
    started = monotonic()
    print("Проверяю первый отклик на вымышленном заказе…", flush=True)
    try:
        result = classify_luna([
            {"role": "system", "content": (
                "Напиши два коротких предложения от лица репетитора, как помочь ученику "
                "с указанной учебной задачей. Не добавляй приветствие, имя, стоимость, "
                "обещания оценок, пробное занятие, время, вопрос или ссылки."
            )},
            {"role": "user", "content": "Геометрия, 7 класс. Трудно видеть свойства на чертеже и объяснять доказательство."},
        ], SCHEMA, timeout=12)
        help_text = " ".join(result["help"].split())
        if not help_text or len(help_text) > 350:
            raise ValueError("Модель вернула текст неожиданной длины.")
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(f"Тест не прошёл: {exc}")
    print(f"Здравствуйте! {help_text}")
    print(f"Тест завершён за {monotonic() - started:.1f} с. Клиентам ничего не отправлено.")
