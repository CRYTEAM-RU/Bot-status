# Запуск панели на status.cryteam.ru (Pterodactyl)

Панель, API и бот — один процесс (`python main.py`). Отдельно ничего запускать не надо:
стартует бот — доступна панель по `/panel`.

## 1. Переменные сервера (вкладка Startup / .env)
```
BOT_TOKEN=...
API_SECRET_KEY=длинный_случайный_ключ
ADMIN_IDS=ваш_telegram_id
PUBLIC_API_URL=https://status.cryteam.ru
```
`API_PORT` задавать не нужно: берётся `SERVER_PORT` (порт выделения сервера). Хост `0.0.0.0`.

## 2. DNS
A-запись `status.cryteam.ru` → IP ноды Pterodactyl (150.241.69.230).
Через Cloudflare: оранжевое облако, SSL/TLS = Full; origin — порт выделения (Cloudflare проксирует только 80/443/8080/8443/2053/2083/2087/2096 и др., поэтому проще вариант с nginx ниже).

## 3. Обратный прокси (nginx на ноде)
Контейнер Pterodactyl слушает только свой порт выделения, 80/443 там нет. Поэтому на самой ноде:
```
cp deploy/nginx-status.cryteam.ru.conf /etc/nginx/sites-available/status.cryteam.ru
# замените 25577 на ваш порт выделения
ln -s /etc/nginx/sites-available/status.cryteam.ru /etc/nginx/sites-enabled/
certbot certonly --webroot -w /var/www/html -d status.cryteam.ru   # или certbot --nginx
nginx -t && systemctl reload nginx
```
Если на ноде нет доступа или nginx — закройте порт выделения от внешнего мира файрволом
(`ufw allow from 127.0.0.1 to any port 25577`), чтобы панель была доступна только через домен.

## 4. Проверка
```
curl https://status.cryteam.ru/api/health
```
Панель: https://status.cryteam.ru/panel (вход мастер-ключом).
