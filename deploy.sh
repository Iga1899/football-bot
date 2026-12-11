#!/usr/bin/env bash
# Установка / обновление футбольного бота на Linux-сервере (Debian/Ubuntu).
# Запуск одной командой (от пользователя с sudo):
#   sudo bash -c "$(curl -fsSL https://raw.githubusercontent.com/Iga1899/football-bot/main/deploy.sh)"
#
# Что делает:
#   - ставит python3, venv, git;
#   - скачивает код из GitHub в /opt/football-bot;
#   - создаёт отдельного системного пользователя footballbot (другие боты не затрагиваются);
#   - спрашивает токен (только при первой установке) и сохраняет в /opt/football-bot/.env;
#   - запускает бота как службу systemd football-bot (круглосуточно, с автоперезапуском);
#   - включает автообновление: каждые 5 минут проверяет GitHub и, если есть новая версия,
#     обновляет код и перезапускает бота.
set -euo pipefail
# при запуске через "su -c" путь к системным командам (useradd и т.п.) может не быть задан
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"

REPO="${REPO:-https://github.com/Iga1899/football-bot.git}"
BRANCH="${BRANCH:-main}"
APP=/opt/football-bot
SERVICE=football-bot
BOT_USER=footballbot

if [ "$(id -u)" -ne 0 ]; then
  echo "Нужны права администратора. Запустите через sudo (или от root)."
  exit 1
fi

echo "== 1/6 Системные пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip git ca-certificates >/dev/null

echo "== 2/6 Пользователь $BOT_USER"
id "$BOT_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin "$BOT_USER"

echo "== 3/6 Код из GitHub -> $APP"
if [ -d "$APP/.git" ]; then
  git -C "$APP" fetch -q origin "$BRANCH"
  git -C "$APP" reset -q --hard "origin/$BRANCH"
else
  TMP="$(mktemp -d)"
  git clone -q --branch "$BRANCH" "$REPO" "$TMP/app"
  if [ -d "$APP" ]; then  # старая установка без git: сохраняем настройки и кэш
    [ -f "$APP/.env" ] && cp -a "$APP/.env" "$TMP/app/.env"
    [ -d "$APP/data" ] && cp -a "$APP/data" "$TMP/app/data"
    rm -rf "$APP"
  fi
  mv "$TMP/app" "$APP"
  rm -rf "$TMP"
fi

echo "== 4/6 Библиотеки Python (первый раз 1-3 минуты)"
[ -x "$APP/venv/bin/python" ] || python3 -m venv "$APP/venv"
"$APP/venv/bin/python" -m pip install -q --upgrade pip
"$APP/venv/bin/python" -m pip install -q -r "$APP/requirements.txt"

echo "== 5/6 Настройки"
if ! grep -qE '^TELEGRAM_TOKEN=.+' "$APP/.env" 2>/dev/null; then
  echo "Вставьте токен бота от @BotFather (в окне cmd вставка - правой кнопкой мыши) и нажмите Enter."
  TOKEN=""
  while [ -z "$TOKEN" ]; do
    read -rp "Токен: " TOKEN </dev/tty
    TOKEN="$(printf '%s' "$TOKEN" | tr -d '[:space:]')"
  done
  read -rp "Ваш Telegram ID от @userinfobot (Enter - пропустить): " TGID </dev/tty || true
  TGID="$(printf '%s' "${TGID:-}" | tr -d '[:space:]')"
  cat > "$APP/.env" <<CONF
TELEGRAM_TOKEN=$TOKEN
DEFAULT_LEAGUE=epl
ALLOWED_USERS=$TGID
VALUE_EDGE=0.05
MAX_ODDS=6
SEASONS=4
CONF
else
  echo "Токен уже сохранён (изменить: sudo nano $APP/.env, затем sudo systemctl restart $SERVICE)"
fi
if ! grep -qE '^API_FOOTBALL_KEY=.+' "$APP/.env" 2>/dev/null; then
  echo
  echo "Ключ API-Football (травмы, личные встречи, Украинская Премьер-лига) — необязательно."
  read -rp "Вставьте ключ или просто нажмите Enter, чтобы пропустить: " APIKEY </dev/tty || true
  APIKEY="$(printf '%s' "${APIKEY:-}" | tr -d '[:space:]')"
  if [ -n "$APIKEY" ]; then
    sed -i '/^API_FOOTBALL_KEY=/d' "$APP/.env"
    echo "API_FOOTBALL_KEY=$APIKEY" >> "$APP/.env"
    echo "Ключ API-Football сохранён."
  fi
fi
if ! grep -qE '^ODDS_API_KEY=.+' "$APP/.env" 2>/dev/null; then
  echo
  echo "Ключ The Odds API (Лига чемпионов, Лига Европы: расписание и коэффициенты) — необязательно."
  read -rp "Вставьте ключ или просто нажмите Enter, чтобы пропустить: " ODDSKEY </dev/tty || true
  ODDSKEY="$(printf '%s' "${ODDSKEY:-}" | tr -d '[:space:]')"
  if [ -n "$ODDSKEY" ]; then
    sed -i '/^ODDS_API_KEY=/d' "$APP/.env"
    echo "ODDS_API_KEY=$ODDSKEY" >> "$APP/.env"
    echo "Ключ The Odds API сохранён."
  fi
fi
mkdir -p "$APP/data"
chown -R root:root "$APP"
chown -R "$BOT_USER": "$APP/data"
chown "$BOT_USER": "$APP/.env"
chmod 600 "$APP/.env"

echo "== 6/6 Службы systemd"
cat > /etc/systemd/system/$SERVICE.service <<UNIT
[Unit]
Description=Football analytics Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
User=$BOT_USER
WorkingDirectory=$APP
ExecStart=$APP/venv/bin/python bot.py
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
UNIT

cat > /usr/local/bin/$SERVICE-update <<'UPD'
#!/usr/bin/env bash
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
# Проверяет GitHub и обновляет бота, если появилась новая версия.
set -euo pipefail
APP=/opt/football-bot
cd "$APP"
git fetch -q origin main
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
  echo "Обновление: $(git rev-parse --short HEAD) -> $(git rev-parse --short origin/main)"
  git reset -q --hard origin/main
  "$APP/venv/bin/python" -m pip install -q -r requirements.txt
  systemctl restart football-bot
  echo "Бот обновлён и перезапущен"
fi
UPD
chmod 755 /usr/local/bin/$SERVICE-update

cat > /etc/systemd/system/$SERVICE-update.service <<UNIT
[Unit]
Description=Update football bot from GitHub

[Service]
Type=oneshot
ExecStart=/usr/local/bin/$SERVICE-update
UNIT

cat > /etc/systemd/system/$SERVICE-update.timer <<UNIT
[Unit]
Description=Check GitHub for football bot updates every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable -q $SERVICE $SERVICE-update.timer
systemctl restart $SERVICE
systemctl start $SERVICE-update.timer
sleep 6
echo
if systemctl is-active -q $SERVICE; then
  echo "✅ ГОТОВО: бот работает круглосуточно. Откройте его в Telegram и нажмите /start"
  echo "   Автообновление из GitHub включено (проверка каждые 5 минут)."
else
  echo "❌ Бот не запустился. Скопируйте текст ниже и пришлите:"
fi
journalctl -u $SERVICE -n 15 --no-pager
echo
echo "Команды: статус - sudo systemctl status $SERVICE | логи - sudo journalctl -u $SERVICE -f"
echo "         обновить сейчас - sudo $SERVICE-update | история обновлений - sudo journalctl -u $SERVICE-update"
