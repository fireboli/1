# Инструкция по развертыванию

## 🚀 Быстрый старт

### Вариант 1: Docker (рекомендуется)

1. **Клонируйте репозиторий:**
   ```bash
   git clone <your-repo-url>
   cd test
   ```

2. **Создайте файл `.env`:**
   ```bash
   cp env.example.txt .env
   ```
   
   Заполните переменные:
   ```env
   TELEGRAM_BOT_TOKEN=ваш_токен
   TELEGRAM_SUPERUSERS=ваш_telegram_id
   ```

3. **Запустите:**
   ```bash
   docker-compose up -d
   ```

4. **Проверьте логи:**
   ```bash
   docker-compose logs -f bot
   ```

### Вариант 2: Локальный запуск

1. **Установите зависимости:**
   ```bash
   pip install -r requirements.txt
   ```

2. **Создайте `.env` файл** (см. выше)

3. **Запустите бота:**
   ```bash
   python -m bot.main
   ```

## 📦 Развертывание на хостинге

### Dockhost.ru

1. **Подготовьте репозиторий на GitHub:**
   - Создайте новый репозиторий
   - Загрузите код в репозиторий

2. **В панели dockhost.ru:**
   - Создайте новый проект
   - Подключите Git репозиторий
   - Выберите `docker-compose.yml` для сборки

3. **Настройте переменные окружения:**
   - В настройках контейнера добавьте переменные из `.env`
   - Или создайте файл `.env` в корне проекта

4. **Настройте сетевой диск:**
   - Создайте сетевой диск для папки `data/`
   - Монтируйте его в контейнер: `/app/data`

5. **Запустите контейнер**

### Другие хостинги (VPS, Cloud)

1. **Подключитесь к серверу:**
   ```bash
   ssh user@your-server
   ```

2. **Установите Docker и Docker Compose:**
   ```bash
   # Ubuntu/Debian
   curl -fsSL https://get.docker.com -o get-docker.sh
   sh get-docker.sh
   ```

3. **Клонируйте репозиторий:**
   ```bash
   git clone <your-repo-url>
   cd test
   ```

4. **Создайте `.env` файл:**
   ```bash
   nano .env
   # Заполните переменные
   ```

5. **Запустите:**
   ```bash
   docker-compose up -d
   ```

6. **Настройте автозапуск (systemd):**
   ```bash
   sudo systemctl enable docker
   ```

## 🔧 Настройка

### Получение токена бота

1. Откройте [@BotFather](https://t.me/BotFather) в Telegram
2. Отправьте `/newbot`
3. Следуйте инструкциям
4. Скопируйте токен в `.env`

### Получение Telegram ID

1. Откройте [@userinfobot](https://t.me/userinfobot) в Telegram
2. Отправьте `/start`
3. Скопируйте ваш ID в `.env` (TELEGRAM_SUPERUSERS)

## 📝 Проверка работы

После запуска бота:

1. Найдите вашего бота в Telegram
2. Отправьте `/start`
3. Если бот отвечает - всё работает!

## 🐛 Устранение проблем

### Бот не запускается

- Проверьте токен в `.env`
- Убедитесь, что файл `.env` существует
- Проверьте логи: `docker-compose logs bot`

### Ошибки базы данных

- Убедитесь, что папка `data/` существует
- Проверьте права доступа к папке
- Удалите файлы БД для пересоздания (если нужно)

### Бот не отвечает

- Проверьте, что бот запущен: `docker-compose ps`
- Проверьте логи на ошибки
- Убедитесь, что токен правильный

## 📚 Дополнительно

- [Документация python-telegram-bot](https://python-telegram-bot.org/)
- [Docker документация](https://docs.docker.com/)
- [Docker Compose документация](https://docs.docker.com/compose/)





