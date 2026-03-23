#!/bin/bash
cd /root/sopostavitel/web-app
npm run build
cp -r dist/* /var/www/sopostavitel/
chown -R www-data:www-data /var/www/sopostavitel
echo '✅ Веб-приложение обновлено'
