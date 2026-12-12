#!/usr/bin/env bash
# One-time: install MySQL on the server and switch the program to it.   bash setup_mysql.sh
#  * installs MySQL (only reachable from the server itself - not open to the internet)
#  * creates the database "supplier_scraper" and the user "scraper" with a random password
#  * writes STORAGE=mysql and the MYSQL_* settings into .env (your other .env lines are kept)
# Afterwards copy your Excel data in once:  .venv/bin/python main.py import-excel
set -e
cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive

echo "== 1/3 MySQL server"
apt-get update -y
apt-get install -y mysql-server openssl
systemctl enable --now mysql

echo "== 2/3 database + user"
PASS=$(openssl rand -base64 30 | tr -dc 'A-Za-z0-9' | cut -c1-24)
mysql <<SQL
CREATE DATABASE IF NOT EXISTS supplier_scraper CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS 'scraper'@'localhost' IDENTIFIED BY '${PASS}';
ALTER USER 'scraper'@'localhost' IDENTIFIED BY '${PASS}';
GRANT ALL PRIVILEGES ON supplier_scraper.* TO 'scraper'@'localhost';
FLUSH PRIVILEGES;
SQL

echo "== 3/3 settings in .env"
touch .env
sed -i -E '/^(STORAGE|MYSQL_HOST|MYSQL_PORT|MYSQL_USER|MYSQL_PASSWORD|MYSQL_DATABASE)=/d' .env
cat >> .env <<ENV

# ---- MySQL (written by setup_mysql.sh)
STORAGE=mysql
MYSQL_HOST=localhost
MYSQL_PORT=3306
MYSQL_USER=scraper
MYSQL_PASSWORD=${PASS}
MYSQL_DATABASE=supplier_scraper
ENV
chmod 600 .env
.venv/bin/pip install -r requirements.txt -q

apt-get clean       # remove downloaded install packages (frees disk space)
echo
echo "MySQL is ready and the program now uses it. Next:"
echo "  .venv/bin/python main.py db-check"
echo "  .venv/bin/python main.py import-excel       (copies Supplier Data.xlsx into the database, once)"
