#!/bin/bash
cd /root/sopostavitel
pkill -9 -f 'python.*bot.py'
sleep 2
source venv/bin/activate
nohup python bot.py > /var/log/sopostavitel_bot.log 2>&1 &
sleep 3
if ps aux | grep -q '[p]ython.*bot.py'; then
    echo '✅ Бот запущен'
    tail -3 /var/log/sopostavitel_bot.log
else
    echo '❌ Ошибка запуска'
    tail -10 /var/log/sopostavitel_bot.log
fi
