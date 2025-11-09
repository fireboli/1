#!/bin/bash
# Скрипт для очистки блокировок базы данных SQLite
# Используйте этот скрипт, если база данных заблокирована

echo "Очистка блокировок базы данных..."

# Удаляем WAL файлы (они будут пересозданы при следующем запуске)
if [ -f "data/moderation.db-wal" ]; then
    echo "Удаление moderation.db-wal..."
    rm -f data/moderation.db-wal
fi

if [ -f "data/moderation.db-shm" ]; then
    echo "Удаление moderation.db-shm..."
    rm -f data/moderation.db-shm
fi

if [ -f "data/economy.db-wal" ]; then
    echo "Удаление economy.db-wal..."
    rm -f data/economy.db-wal
fi

if [ -f "data/economy.db-shm" ]; then
    echo "Удаление economy.db-shm..."
    rm -f data/economy.db-shm
fi

echo "Готово! Перезапустите бота."





