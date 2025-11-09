# Инструкция по загрузке на GitHub

## 📤 Шаг 1: Создание репозитория на GitHub

1. Перейдите на [GitHub.com](https://github.com)
2. Нажмите кнопку **"New repository"** (или **"+"** → **"New repository"**)
3. Заполните:
   - **Repository name:** `telegram-bot` (или любое другое имя)
   - **Description:** Описание вашего бота
   - **Visibility:** Выберите Public или Private
   - **НЕ** добавляйте README, .gitignore или лицензию (они уже есть)
4. Нажмите **"Create repository"**

## 📥 Шаг 2: Инициализация Git в проекте

Откройте терминал в папке `test` и выполните:

```bash
# Инициализация Git репозитория
git init

# Добавление всех файлов
git add .

# Первый коммит
git commit -m "Initial commit: Telegram moderation bot"

# Добавление удалённого репозитория (замените YOUR_USERNAME и REPO_NAME)
git remote add origin https://github.com/YOUR_USERNAME/REPO_NAME.git

# Переименование ветки в main (если нужно)
git branch -M main

# Отправка на GitHub
git push -u origin main
```

## 🔐 Шаг 3: Настройка доступа (если репозиторий приватный)

Если репозиторий приватный, для деплоя на хостинг может понадобиться Personal Access Token:

1. GitHub → **Settings** → **Developer settings** → **Personal access tokens** → **Tokens (classic)**
2. Нажмите **"Generate new token"**
3. Выберите scope: `repo` (полный доступ к репозиториям)
4. Скопируйте токен (он показывается только один раз!)

## ✅ Проверка

После выполнения команд:
- Откройте ваш репозиторий на GitHub
- Убедитесь, что все файлы загружены
- Проверьте, что файл `.env` **НЕ** загружен (он в `.gitignore`)

## 📝 Важные замечания

⚠️ **НИКОГДА не коммитьте файл `.env`!**
- Он содержит секретные данные (токен бота)
- Файл уже добавлен в `.gitignore`

⚠️ **Перед каждым коммитом проверяйте:**
```bash
git status
```

## 🔄 Обновление кода

После изменений:

```bash
git add .
git commit -m "Описание изменений"
git push
```

## 📚 Полезные команды Git

```bash
# Проверка статуса
git status

# Просмотр изменений
git diff

# Просмотр истории
git log

# Отмена изменений в файле
git checkout -- filename

# Удаление файла из Git (но не с диска)
git rm --cached filename
```





