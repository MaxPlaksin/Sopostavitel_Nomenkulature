#!/bin/bash
# Скрипт для обновления SSL сертификата после распространения DNS

echo 'Проверяю DNS...'
DNS_RESULT=$(dig +short sopostavitel.ru A)
if [ "$DNS_RESULT" != "94.241.170.219" ]; then
    echo "⚠️ DNS еще не настроен. Текущий IP: $DNS_RESULT"
    echo "Ожидаемый IP: 94.241.170.219"
    exit 1
fi

echo '✅ DNS настроен, получаю SSL сертификат...'
systemctl stop nginx
certbot certonly --standalone -d sopostavitel.ru -d www.sopostavitel.ru --non-interactive --agree-tos --email admin@sopostavitel.ru --preferred-challenges http
systemctl start nginx

if [ -f /etc/letsencrypt/live/sopostavitel.ru/fullchain.pem ]; then
    echo 'Обновляю конфигурацию Nginx...'
    sed -i 's|ssl_certificate /etc/nginx/ssl/sopostavitel.crt|ssl_certificate /etc/letsencrypt/live/sopostavitel.ru/fullchain.pem|' /etc/nginx/sites-available/sopostavitel
    sed -i 's|ssl_certificate_key /etc/nginx/ssl/sopostavitel.key|ssl_certificate_key /etc/letsencrypt/live/sopostavitel.ru/privkey.pem|' /etc/nginx/sites-available/sopostavitel
    nginx -t && systemctl reload nginx
    echo '✅ SSL сертификат обновлен!'
else
    echo '⚠️ Не удалось получить сертификат. Используется временный.'
fi
