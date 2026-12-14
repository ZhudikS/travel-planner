"""Idempotent loader for fictional educational sample records."""
from app import app, seed_demo_data

if __name__ == "__main__":
    first, second = seed_demo_data(app)
    print(f"Демонстрационные данные готовы: поездки #{first} и #{second}.")
    print("Повторный запуск не создаёт дубликаты и не удаляет пользовательские записи.")
