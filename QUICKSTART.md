# 🚀 Быстрый старт

## 1️⃣ Подготовка

```bash
# Перейдите в папку проекта
cd test

# Создайте файл .env из примера
cp env.example.txt .env

# Отредактируйте .env и укажите:
# - TELEGRAM_BOT_TOKEN (получите у @BotFather)
# - TELEGRAM_SUPERUSERS (ваш Telegram ID от @userinfobot)
```

## 2️⃣ Запуск (выберите один вариант)

### Вариант A: Docker (рекомендуется)
```bash
docker-compose up -d
```

### Вариант B: Локально
```bash
pip install -r requirements.txt
python -m bot.main
```

## 3️⃣ Проверка

1. Найдите вашего бота в Telegram
2. Отправьте `/start`
3. Если бот отвечает - всё работает! ✅

## 📤 Загрузка на GitHub

См. файл `GIT_SETUP.md` для подробных инструкций.

## 📦 Развертывание на хостинг

См. файл `DEPLOY.md` для инструкций по деплою.

## ❓ Проблемы?

- Проверьте логи: `docker-compose logs bot`
- Убедитесь, что `.env` файл создан и заполнен
- Проверьте, что токен бота правильный





